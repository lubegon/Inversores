"""Scraper Values: Historial -> primera fila -> SQLite.

Lee `storage/values-monitors.json` y, por cada monitor:
- lo selecciona en el árbol (Almacenamiento de energía)
- abre el detalle `#maxSeld`
- hace click en el ícono de Historial
- extrae SOLO la primera fila de la tabla de Historial
- persiste en SQLite (`Voltage  Values.sqlite`) con una tabla por monitor

Config `.env`:
- `VALUES_INSPECTION_URL`
- `HEADLESS` (default True)
- `VALUES_LIMIT_MONITORS` (opcional)
- `VALUES_TURBO` (opcional; 1 evita reset pesado por monitor)
- `VALUES_USE_DEVICE_LIST` (opcional; default: igual a TURBO; abre monitores desde la lista/búsqueda)

Selectores Historial (opcionales):
- `VALUES_SEL_HISTORY_ICON` (puede ser selector único o lista separada por `||` o JSON array)
- `VALUES_SEL_HISTORY_READY` (idem; por defecto espera una `div.el-table` bajo `#maxSeld`)

Selectores tabla (opcionales):
- `VALUES_SEL_HISTORY_TABLE` (default: "#maxSeld div.el-table")
- `VALUES_SEL_HISTORY_HEADER` (default: "thead tr th")
- `VALUES_SEL_HISTORY_ROW` (default: "tbody tr")
- `VALUES_SEL_HISTORY_CELLS` (default: "td")
"""

# Creado por Luis G.
from __future__ import annotations

import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright
from typing import Any

_PENDING_VALUES_PLANTS: list[dict[str, Any]] = []
_PENDING_VALUES_DEVICES: list[dict[str, Any]] = []
_PENDING_VALUES_TELEMETRY: list[dict[str, Any]] = []

from .common import (
    DEVICE_SEARCH_SELECTOR,
    MonitorRef,
    RunLogger,
    _is_login_screen,
    connect_db,
    dump_debug,
    ensure_fresh_storage_state_path,
    ensure_meta_tables,
    ensure_monitor_table,
    env_flag,
    launch_browser,
    update_sync_status,
    values_inspection_url,
    values_login_if_needed,
    values_open_inspection_from_menu,
    values_sel_pass,
    monitor_table_name,
    read_json,
    safe_identifier,
    stable_suffix,
)

from .navigate_history import (
    _ensure_energy_storage_tree_open,
    _expand_energy_storage,
    _find_monitor_node_with_scroll,
    _get_tree_root,
    _open_detail_from_device_list,
    _reset_to_inspection_for_next,
    _return_to_device_list,
    _tree_get_scroll_el,
    _tree_scroll_state,
)

from . import navigate_history as _navhist


VALUES_COLUMNS_TO_EXTRACT: list[str] = [
    "Marca de Tiempo",
    "Battery Voltage(V)",
    "PV1 Voltage(V)",
    "PV2 Voltage(V)",
    "Inverter Voltage(V)",
    "BMS battery voltage(V)",
    "load current(A)",
    "Batt Current(A)",
    "PV1 Charger Current(A)",
    "PV1 Charger Power(W)",
    "PV2 Charger Power(W)",
    "PV Total Charger Power(W)",
    "SOC(%)",
    "PLoad(W)",
    "PGrid(W)",
    "work state",
    "Grid Voltage(V)",
    "Software version",
    "rated power(W)",
    "Inverter current(A)",
    "grid current(A)",
    "PInverter(W)",
    "SInverter(VA)",
    "SGrid(VA)",
    "SLoad(VA)",
    "Qinverter(var)",
    "Qgrid(var)",
    "Qload(var)",
    "Inverter frequency(Hz)",
    "Grid frequency(Hz)",
    "AC radiator temperature(°C)",
    "Transformer temperature(°C)",
    "DC radiator temperature(°C)",
    "accumulated charger power(kWh)",
    "accumulated discharger power(kWh)",
    "accumulated buy power(kWh)",
    "Accumulated Sell Power(kWh)",
    "Accumulated Load Power(kWh)",
    "Accumulated Self_Use Power(kWh)",
    "batt power(W)",
    "charger work enable",
    "PV Cumulative Power Generation(kWh)",
    "BMS battery temperature(°C)",
]


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(str(raw).strip().replace("_", ""))
    except Exception:
        return default


def _parse_selector_list(raw: str, defaults: list[str]) -> list[str]:
    raw = (raw or "").strip()
    if not raw:
        return defaults
    if raw.startswith("["):
        try:
            import json as _json

            parsed = _json.loads(raw)
            out = [str(x).strip() for x in parsed if str(x).strip()]
            return out or defaults
        except Exception:
            return defaults
    if "||" in raw:
        out = [s.strip() for s in raw.split("||") if s.strip()]
        return out or defaults
    return [raw]


def _click_first_fast(page, selectors: list[str], *, timeout_ms: int = 6_000) -> bool:
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            loc.wait_for(state="visible", timeout=timeout_ms)
        except Exception:
            try:
                loc.wait_for(state="attached", timeout=max(1_000, int(timeout_ms / 2)))
            except Exception:
                continue
        try:
            loc.click(timeout=8_000)
        except Exception:
            try:
                loc.click(timeout=8_000, force=True)
            except Exception:
                continue
        return True
    return False


def _wait_history_headers(page, *, timeout_ms: int = 20_000) -> None:
    """Espera a que la tabla de Historial muestre headers esperados.

    Evita extraer desde otro `el-table` dentro de `#maxSeld`.
    """

    expected = [
        "battery voltage",
        "pv1 voltage",
        "soc",
        "pload",
    ]
    page.wait_for_function(
        r"""(expected) => {
  const root = document.querySelector('#maxSeld');
  if (!root) return false;
  const tables = Array.from(root.querySelectorAll('div.el-table'));
  if (!tables.length) return false;
  const norm = (s) => (s || '').toLowerCase().replace(/\s+/g, ' ').trim();
  for (const t of tables) {
    const ths = Array.from(t.querySelectorAll('.el-table__header-wrapper th'));
    const txt = norm(ths.map(th => (th.innerText || th.textContent || '')).join(' '));
    let hits = 0;
    for (const k of expected) {
      if (txt.includes(k)) hits++;
    }
    if (hits >= 2) return true;
  }
  return false;
}""",
        expected,
        timeout=timeout_ms,
    )


def _resolve_history_table_locator(page, *, base_sel: str):
    """Devuelve el locator de la tabla ElementUI dentro de #maxSeld que parece ser Historial."""

    candidates = page.locator(base_sel)
    try:
        n = candidates.count()
    except Exception:
        n = 0
    n = min(n, 8)
    if n <= 0:
        return page.locator(base_sel).first

    keys = [
        "battery voltage",
        "pv1 voltage",
        "soc",
        "pload",
    ]
    for i in range(n):
        t = candidates.nth(i)
        try:
            ths = t.locator(".el-table__header-wrapper th")
            header_txt = " ".join([x.strip() for x in ths.all_inner_texts() if x and x.strip()]).lower()
        except Exception:
            header_txt = ""
        hits = sum(1 for k in keys if k in header_txt)
        if hits >= 2:
            return t

    return candidates.first


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_header_key(text: str) -> str:
    # Normalización tolerante para empatar headers UI (mayúsculas, espacios, guiones, etc.).
    t = " ".join((text or "").split()).strip().lower()
    t = t.replace("_", " ")
    t = " ".join(t.split())
    return t


def _filter_row_to_fixed_columns(
    row_data: dict[str, str],
    *,
    fixed_columns: list[str],
) -> dict[str, str | None]:
    by_norm: dict[str, str] = {}
    for k, v in row_data.items():
        nk = _normalize_header_key(k)
        by_norm[nk] = v
    out: dict[str, str | None] = {}
    for col in fixed_columns:
        nk = _normalize_header_key(col)
        out[col] = by_norm.get(nk)
    return out


def _build_elementui_header_map(table) -> dict[str, tuple[str, bool]]:
    """Construye un mapa normalizado header->(col_class, is_fixed) vía una sola llamada JS (<5ms).

    Ignora encabezados clonados con clase `.is-hidden` dentro de `.el-table__fixed-header-wrapper`
    para no mapear columnas del cuerpo principal hacia el wrapper fijo vacío.
    """
    table = table.first
    table.wait_for(state="attached", timeout=20_000)
    h = table.element_handle()
    if h is None:
        return {}
    raw = h.evaluate(
        r"""(root) => {
            const norm = (s) => (s || '').toLowerCase().replace(/_/g, ' ').replace(/\s+/g, ' ').trim();
            const readHeaders = (sel, isFixed) => {
                const out = [];
                for (const th of root.querySelectorAll(sel)) {
                    if (th.classList.contains('is-hidden')) continue;
                    const txt = norm(th.innerText || th.textContent || '');
                    const m = (th.className || '').match(/(el-table_\d+_column_\d+)/);
                    if (txt && m) out.push([txt, m[1], isFixed]);
                }
                return out;
            };
            return readHeaders('.el-table__fixed-header-wrapper th', true)
                .concat(readHeaders('.el-table__header-wrapper th', false));
        }"""
    )
    mapping: dict[str, tuple[str, bool]] = {}
    for nk, col_cls, is_fixed in (raw or []):
        if nk and nk not in mapping:
            mapping[nk] = (col_cls, bool(is_fixed))
    return mapping


def _extract_first_row_fixed_columns_elementui_cached(
    page,
    *,
    table,
    fixed_columns: list[str],
    header_map: dict[str, tuple[str, bool]],
) -> dict[str, str | None]:
    """Extrae la primera fila usando un header_map cacheado y lectura en bloque (evaluate).

    Reduce roundtrips Playwright (muy importante para performance).
    """

    table = table.first
    table.wait_for(state="visible", timeout=60_000)

    # Asegurar que haya al menos una fila renderizada.
    try:
        table.locator(".el-table__body-wrapper tbody tr").first.wait_for(state="visible", timeout=60_000)
    except Exception:
        table.locator(".el-table__fixed-body-wrapper tbody tr").first.wait_for(state="visible", timeout=60_000)

    h = table.element_handle()
    if h is None:
        raise RuntimeError("No se pudo obtener element_handle() de la tabla")

    row_maps = h.evaluate(
        r"""(root) => {
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const readRow = (rowSel) => {
    const row = root.querySelector(rowSel);
    if (!row) return { byClass: {}, firstText: '' };
    const tds = Array.from(row.querySelectorAll('td'));
    const byClass = {};
    let firstText = '';
    for (let i = 0; i < tds.length; i++) {
      const td = tds[i];
      const m = (td.className || '').match(/(el-table_\d+_column_\d+)/);
      const cls = m ? m[1] : '';
      const cell = td.querySelector('.cell');
      const txt = norm(cell ? cell.innerText : td.innerText);
      if (i === 0) firstText = txt;
      if (cls) byClass[cls] = txt;
    }
    return { byClass, firstText };
  };
  return {
    fixed: readRow('.el-table__fixed-body-wrapper tbody tr'),
    main: readRow('.el-table__body-wrapper tbody tr'),
  };
}""",
    )

    fixed_by_cls = (row_maps or {}).get("fixed", {}).get("byClass", {}) or {}
    main_by_cls = (row_maps or {}).get("main", {}).get("byClass", {}) or {}
    fixed_first = (row_maps or {}).get("fixed", {}).get("firstText", "") or ""

    out: dict[str, str | None] = {}
    for wanted in fixed_columns:
        nk = _normalize_header_key(wanted)
        col_info = header_map.get(nk)
        if col_info:
            col_cls, is_fixed = col_info
            raw = fixed_by_cls.get(col_cls) if is_fixed else main_by_cls.get(col_cls)
            val = " ".join(str(raw or "").split()).strip()
            out[wanted] = val if val else None
        else:
            out[wanted] = None

    # Fallback: si "Marca de Tiempo" no se pudo mapear por header, intentar desde primera celda fija.
    if (
        out.get("Marca de Tiempo") is None
        or str(out.get("Marca de Tiempo") or "").strip() == ""
    ) and fixed_first:
        out["Marca de Tiempo"] = fixed_first

    return out


def _extract_first_row(page, *, table_sel: str, header_sel: str, row_sel: str, cell_sel: str):
    table = page.locator(table_sel).first
    table.wait_for(state="visible", timeout=60_000)

    # Esperar a que al menos una celda tenga texto (a veces la tabla aparece antes que los datos).
    try:
        main_first_cell = table.locator(".el-table__body-wrapper tbody tr").first.locator("td .cell").first
        fixed_first_cell = table.locator(".el-table__fixed-body-wrapper tbody tr").first.locator("td .cell").first
        for _ in range(40):
            main_txt = ""
            fixed_txt = ""
            try:
                main_txt = (main_first_cell.inner_text() or "").strip()
            except Exception:
                pass
            try:
                fixed_txt = (fixed_first_cell.inner_text() or "").strip()
            except Exception:
                pass
            if main_txt or fixed_txt:
                break
            page.wait_for_timeout(500)
    except Exception:
        pass

    def _best_text_list(selectors: list[str]) -> list[str]:
        best: list[str] = []
        best_non_empty = -1
        best_count = -1
        for sel in selectors:
            loc = table.locator(sel)
            texts: list[str] = []
            non_empty = 0
            try:
                n = loc.count()
            except Exception:
                n = 0
            for i in range(n):
                try:
                    txt = " ".join((loc.nth(i).inner_text() or "").split()).strip()
                except Exception:
                    txt = ""
                texts.append(txt)
                if txt:
                    non_empty += 1
            if non_empty > best_non_empty or (non_empty == best_non_empty and len(texts) > best_count):
                best = texts
                best_non_empty = non_empty
                best_count = len(texts)
        return best

    def _read_part(
        *,
        headers_selectors: list[str],
        row_selector: str,
        cell_selectors: list[str],
    ) -> tuple[list[str], list[str]]:
        headers_raw = _best_text_list(headers_selectors)
        headers = [h for h in headers_raw if h]

        row = table.locator(row_selector).first
        row.wait_for(state="visible", timeout=60_000)
        best_values: list[str] = []
        best_non_empty = -1
        best_count = -1
        for sel in cell_selectors:
            loc = row.locator(sel)
            values: list[str] = []
            non_empty = 0
            try:
                n = loc.count()
            except Exception:
                n = 0
            for i in range(n):
                try:
                    val = " ".join((loc.nth(i).inner_text() or "").split()).strip()
                except Exception:
                    val = ""
                values.append(val)
                if val:
                    non_empty += 1
            if non_empty > best_non_empty or (non_empty == best_non_empty and len(values) > best_count):
                best_values = values
                best_non_empty = non_empty
                best_count = len(values)

        return headers, best_values

    def _pair(headers: list[str], values: list[str]) -> dict[str, str]:
        data: dict[str, str] = {}
        for idx, val in enumerate(values):
            key = headers[idx] if idx < len(headers) and headers[idx] else f"col_{idx+1}"
            data[key] = val
        return data

    # 1) Intento con selectors provistos (parte scrollable)
    try:
        headers_main, values_main = _read_part(
            headers_selectors=[header_sel],
            row_selector=row_sel,
            cell_selectors=[cell_sel, "td .cell", "td"],
        )
    except Exception:
        headers_main, values_main = [], []

    data_main = _pair(headers_main, values_main) if (headers_main or values_main) else {}

    # 2) Parte fija ElementUI (columna "Marca de tiempo" suele estar aquí)
    headers_fixed, values_fixed = [], []
    try:
        headers_fixed, values_fixed = _read_part(
            headers_selectors=[
                ".el-table__fixed-header-wrapper th div span div",
                ".el-table__fixed-header-wrapper th .cell",
                ".el-table__fixed-header-wrapper th",
            ],
            row_selector=".el-table__fixed-body-wrapper tbody tr",
            cell_selectors=["td .cell", "td"],
        )
    except Exception:
        pass
    data_fixed = _pair(headers_fixed, values_fixed) if (headers_fixed or values_fixed) else {}

    # 3) Fallbacks típicos ElementUI si lo anterior no trajo nada útil
    if not (data_fixed or data_main) or not any((v or "").strip() for v in list(data_fixed.values()) + list(data_main.values())):
        try:
            headers_main, values_main = _read_part(
                headers_selectors=[
                    ".el-table__header-wrapper th div span div",
                    ".el-table__header-wrapper th .cell",
                    ".el-table__header-wrapper th",
                ],
                row_selector=".el-table__body-wrapper tbody tr",
                cell_selectors=["td .cell", "td"],
            )
            data_main = _pair(headers_main, values_main)
        except Exception:
            pass
        try:
            headers_fixed, values_fixed = _read_part(
                headers_selectors=[
                    ".el-table__fixed-header-wrapper th div span div",
                    ".el-table__fixed-header-wrapper th .cell",
                    ".el-table__fixed-header-wrapper th",
                ],
                row_selector=".el-table__fixed-body-wrapper tbody tr",
                cell_selectors=["td .cell", "td"],
            )
            data_fixed = _pair(headers_fixed, values_fixed)
        except Exception:
            pass

    # Unir (fixed primero para que quede al inicio en headers)
    headers: list[str] = []
    seen_norm: set[str] = set()
    for h in headers_fixed + headers_main:
        nh = _normalize_header_key(h)
        if not nh or nh in seen_norm:
            continue
        seen_norm.add(nh)
        headers.append(h)

    data: dict[str, str] = {}
    data.update(data_fixed)
    existing_norm = {_normalize_header_key(x) for x in data.keys()}
    for k, v in data_main.items():
        nk = _normalize_header_key(k)
        if nk and nk not in existing_norm:
            data[k] = v
            existing_norm.add(nk)
        else:
            # si el key ya existe por fixed (o está vacío), no sobrescribir
            continue

    return headers, data


def _normalize_column_name(header_text: str) -> str:
    # column_name SQL-safe (no espacios, no símbolos).
    base = safe_identifier(header_text).lower()
    if not base:
        base = "x"
    return f"c_{base}_{stable_suffix(header_text, length=6)}"


def _upsert_meta_monitor(
    conn: sqlite3.Connection,
    *,
    monitor_key: str,
    monitor_name: str,
    table_name: str,
    seen_at: str,
) -> None:
    conn.execute(
        """
        INSERT INTO meta_monitors (monitor_key, monitor_name, table_name, last_seen_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(monitor_key) DO UPDATE SET
            monitor_name=excluded.monitor_name,
            table_name=excluded.table_name,
            last_seen_at=excluded.last_seen_at
        """,
        (monitor_key, monitor_name, table_name, seen_at),
    )



def _upsert_meta_columns(
    conn: sqlite3.Connection,
    *,
    table_name: str,
    header_texts: list[str],
) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for h in header_texts:
        col = _normalize_column_name(h)
        mapping[h] = col
        conn.execute(
            """
            INSERT INTO meta_columns (table_name, header_text, column_name)
            VALUES (?, ?, ?)
            ON CONFLICT(table_name, header_text) DO UPDATE SET
                column_name=excluded.column_name
            """,
            (table_name, h, col),
        )
    return mapping


def _insert_row(
    conn: sqlite3.Connection,
    *,
    table_name: str,
    captured_at: str,
    row_timestamp: str | None,
    columns: dict[str, str],
    values_by_header: dict[str, str],
    monitor_key: str = "",
    monitor_name: str = "",
    has_valid_data: bool = True,
) -> None:
    cols: list[str] = ["captured_at", "row_timestamp"]
    params: list[object] = [captured_at, row_timestamp]

    for header_text, value in values_by_header.items():
        col = columns.get(header_text)
        if not col:
            continue
        cols.append(col)
        params.append(value)

    placeholders = ",".join(["?"] * len(cols))
    sql_cols = ",".join(cols)
    conn.execute(
        f"INSERT INTO {table_name} ({sql_cols}) VALUES ({placeholders})",
        params,
    )

    mkey = monitor_key or table_name
    mname = monitor_name or table_name
    _PENDING_VALUES_PLANTS.append({
        "provider": "values",
        "plant_id": mkey,
        "name": mname,
        "metadata": {"table_name": table_name},
    })
    _PENDING_VALUES_DEVICES.append({
        "provider": "values",
        "plant_id": mkey,
        "device_key": table_name,
        "device_name": mname,
        "device_type": "Inverter",
        "metadata": {"table_name": table_name},
    })
    if has_valid_data:
        metrics_payload = dict(values_by_header)
        metrics_payload["monitor_name"] = mname
        metrics_payload["device_name"] = mname
        metrics_payload["table_name"] = table_name
        _PENDING_VALUES_TELEMETRY.append({
            "provider": "values",
            "device_key": table_name,
            "update_time": row_timestamp or "",
            "status": "Normal",
            "metrics": metrics_payload,
            "inserted_at": captured_at,
        })


def main() -> None:
    base_dir = Path(__file__).resolve().parents[2]
    load_dotenv(dotenv_path=base_dir / ".env")

    log = RunLogger(base_dir, log_filename="last_values_scrape.log")
    inspection_url = values_inspection_url()
    log.step(f"Values scrape: iniciar (URL: {inspection_url})")

    table_sel = os.getenv("VALUES_SEL_HISTORY_TABLE") or "#maxSeld div.el-table"
    header_sel = (
        os.getenv("VALUES_SEL_HISTORY_HEADER")
        or ".el-table__header-wrapper th div span div, .el-table__header-wrapper th .cell, .el-table__header-wrapper th"
    )
    row_sel = os.getenv("VALUES_SEL_HISTORY_ROW") or ".el-table__body-wrapper tbody tr"
    cell_sel = os.getenv("VALUES_SEL_HISTORY_CELLS") or "td .cell"

    headless = env_flag("HEADLESS", True)
    turbo = env_flag("VALUES_TURBO", True)
    profile = env_flag("VALUES_PROFILE", False)
    use_device_list = env_flag("VALUES_USE_DEVICE_LIST", True)
    reset_every_raw = (os.getenv("VALUES_RESET_EVERY") or "").strip()
    try:
        reset_every = int(reset_every_raw) if reset_every_raw else 0
    except Exception:
        reset_every = 0
    tree_max_steps_raw = (os.getenv("VALUES_TREE_MAX_STEPS") or "").strip()
    try:
        tree_max_steps = int(tree_max_steps_raw) if tree_max_steps_raw else None
    except Exception:
        tree_max_steps = None
    storage_dir = base_dir / "storage"
    state_path = ensure_fresh_storage_state_path(base_dir)
    monitors_path = storage_dir / "values-monitors.json"
    if not monitors_path.exists():
        raise SystemExit(
            "No existe storage/values-monitors.json. Ejecuta primero: python values_discover_monitors.py"
        )

    monitors_raw = read_json(monitors_path)
    monitors: list[MonitorRef] = [MonitorRef(**m) for m in monitors_raw.get("monitors", [])]
    if not monitors:
        raise SystemExit("No hay monitores en storage/values-monitors.json")

    limit_raw = (os.getenv("VALUES_LIMIT_MONITORS") or "").strip()
    if limit_raw:
        try:
            limit_n = int(limit_raw)
        except Exception:
            limit_n = 0
        if limit_n > 0:
            monitors = monitors[:limit_n]
            print(f"VALUES_LIMIT_MONITORS={limit_n} -> se procesarán {len(monitors)}", flush=True)

    default_history_icon_selectors = [
        "#maxSeld > div > div.seft-log-newTop > div.cer-Dev > i.el-tooltip.iconfont.eb-fs20.icon-a-mingchenglishirizhi3",
        "xpath=//*[@id='maxSeld']/div/div[1]/div[2]/i[5]",
        "i.icon-a-mingchenglishirizhi3",
    ]
    default_history_ready_selectors = [
        "#maxSeld div.el-table",
        "div.el-table",
    ]
    history_icon_selectors = _parse_selector_list(
        os.getenv("VALUES_SEL_HISTORY_ICON") or "",
        default_history_icon_selectors,
    )
    history_ready_selectors = _parse_selector_list(
        os.getenv("VALUES_SEL_HISTORY_READY") or "",
        default_history_ready_selectors,
    )

    debug_dir = storage_dir / "values-scrape"
    debug_dir.mkdir(parents=True, exist_ok=True)

    conn = connect_db(base_dir)
    ensure_meta_tables(conn)
    conn.commit()

    with sync_playwright() as p:
        browser = launch_browser(p, headless=headless)
        if state_path:
            context = browser.new_context(storage_state=str(state_path), ignore_https_errors=True)
        else:
            context = browser.new_context(ignore_https_errors=True)

        fast_mode = env_flag("VALUES_FAST", False)
        if fast_mode:
            print("VALUES_FAST=1: bloqueando images/fonts/media para acelerar", flush=True)

            def _route_fast(route, request):
                try:
                    rtype = (request.resource_type or "").lower()
                    if rtype in {"image", "media", "font"}:
                        return route.abort()

                    url = (request.url or "").lower()
                    if any(ext in url for ext in [".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".woff", ".woff2", ".ttf", ".mp4", ".webm"]):
                        return route.abort()
                except Exception:
                    pass
                return route.continue_()

            try:
                context.route("**/*", _route_fast)
            except Exception:
                pass

        page = context.new_page()
        default_timeout_ms = _env_int("VALUES_DEFAULT_TIMEOUT_MS", 30_000)
        nav_timeout_ms = _env_int("VALUES_NAV_TIMEOUT_MS", 60_000)
        page.set_default_timeout(default_timeout_ms)
        page.set_default_navigation_timeout(nav_timeout_ms)

        try:
            # Ir a inspección y preparar vista
            if state_path:
                page.goto(inspection_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
            else:
                from .common import values_login_url
                page.goto(values_login_url(), wait_until="domcontentloaded", timeout=nav_timeout_ms)

            logged_in = values_login_if_needed(page, context=context, base_dir=base_dir, log=log)
            if logged_in:
                try:
                    page.locator(
                        ".el-menu, .eb-menu, span:has-text('Equipo'), span:has-text('Device')"
                    ).first.wait_for(state="attached", timeout=20_000)
                except Exception:
                    pass
                page.wait_for_timeout(1_000)
            if logged_in or "#/system/device" not in (page.url or "").lower():
                page.goto(inspection_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                page.wait_for_timeout(1_500)

            search_ready = False
            try:
                page.locator(DEVICE_SEARCH_SELECTOR).first.wait_for(state="visible", timeout=12_000)
                search_ready = True
            except Exception:
                search_ready = False

            if not search_ready:
                values_open_inspection_from_menu(page)
                try:
                    page.locator(DEVICE_SEARCH_SELECTOR).first.wait_for(state="visible", timeout=10_000)
                    search_ready = True
                except Exception:
                    page.goto(inspection_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                    try:
                        page.locator(
                            f"{DEVICE_SEARCH_SELECTOR}, .el-table__body-wrapper tbody tr, div.device-detail-tree-box-left"
                        ).first.wait_for(state="attached", timeout=20_000)
                    except Exception:
                        pass

            try:
                page.locator(
                    ".el-table__body-wrapper tbody tr, .el-table__fixed-body-wrapper tbody tr, div.device-detail-tree-box-left"
                ).first.wait_for(state="attached", timeout=25_000)
            except Exception:
                pass

            tree_node_count = 0
            try:
                tree_node_count = page.locator("div.device-detail-tree-box-left .el-tree-node").count()
            except Exception:
                tree_node_count = 0

            if tree_node_count <= 2 and not use_device_list:
                log.step("Árbol sin nodos hoja en ValueClouds V2.48; activando búsqueda por tabla central.")
                use_device_list = True

            # Alinear filtro de categoría con discover_monitors.py (best-effort)
            try:
                _ensure_energy_storage_tree_open(page, wait_monitors=False)
            except Exception:
                pass

            if not use_device_list:
                _ensure_energy_storage_tree_open(page)
                tree = _get_tree_root(page)
                tree.wait_for(state="attached", timeout=60_000)
            else:
                tree = _get_tree_root(page)

            log.ok(
                f"Vista lista en {page.url} | monitores={len(monitors)} | "
                f"modo={'lista' if use_device_list else 'arbol'} | "
                f"tree_nodes={tree_node_count} | turbo={turbo}"
            )

            elementui_header_map: dict[str, tuple[str, bool]] | None = None

            if turbo:
                print(
                    "VALUES_TURBO=1: evitando reset pesado por monitor (solo resetea en fallo)",
                    flush=True,
                )
                if use_device_list:
                    print(
                        "VALUES_USE_DEVICE_LIST=1: abriendo monitores desde la lista (búsqueda) para acelerar",
                        flush=True,
                    )
                if reset_every > 0:
                    print(f"VALUES_RESET_EVERY={reset_every}: forzará reset pesado cada N monitores", flush=True)
                if tree_max_steps is not None:
                    print(f"VALUES_TREE_MAX_STEPS={tree_max_steps}: override max_steps búsqueda árbol", flush=True)

            ok_count = 0
            no_data_count = 0
            err_count = 0
            consecutive_errors = 0

            for idx, mon in enumerate(monitors, start=1):
                mon_key = mon.external_id or mon.name
                table_name = monitor_table_name(mon_key)
                t0 = time.perf_counter()
                update_sync_status("values", idx, len(monitors), "syncing", base_dir)
                print(f"[{idx}/{len(monitors)}] {mon.name}", flush=True)

                try:
                    if _is_login_screen(page, values_sel_pass()):
                        log.warn("Sesión expirada en Values durante recorrido. Re-autenticando in-place...")
                        values_login_if_needed(page, context=context, base_dir=base_dir, log=log)
                        page.goto(inspection_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                        _return_to_device_list(page, inspection_url, require_search_input=use_device_list)
                        try:
                            _ensure_energy_storage_tree_open(page, wait_monitors=False)
                        except Exception:
                            pass

                    # En turbo, intentar el flujo rápido y, si falla, hacer reset 1 vez.
                    max_attempts = 2 if turbo else 1
                    last_err: Exception | None = None

                    headers: list[str] = []
                    row_data: dict[str, str] = {}
                    filtered: dict[str, str | None] = {}

                    for attempt in range(1, max_attempts + 1):
                        try:
                            t_attempt0 = time.perf_counter()
                            t_select = 0.0
                            t_detail = 0.0
                            t_history = 0.0
                            t_ready = 0.0
                            t_extract = 0.0

                            # Si venimos de un fallo, o forzamos reset periódico, volver a la vista limpia.
                            if attempt > 1 or (turbo and reset_every > 0 and idx % reset_every == 0):
                                if use_device_list:
                                    _return_to_device_list(page, inspection_url, require_search_input=True)
                                else:
                                    tree = _reset_to_inspection_for_next(page, inspection_url)

                            # Seleccionar monitor en la tabla central o en el árbol
                            max_steps = tree_max_steps if tree_max_steps is not None else 120
                            t1 = time.perf_counter()
                            opened_from_list = False
                            if use_device_list:
                                # Si ya estamos en la lista, no forzar retorno (evita coste duplicado).
                                try:
                                    si = page.locator(DEVICE_SEARCH_SELECTOR).first
                                    in_list = (
                                        "newdetail" not in (page.url or "").lower()
                                        and si.count() > 0
                                        and si.is_visible()
                                    )
                                except Exception:
                                    in_list = False
                                if not in_list:
                                    _return_to_device_list(page, inspection_url, require_search_input=True)
                                if tree_node_count <= 2:
                                    _open_detail_from_device_list(page, mon.name)
                                    opened_from_list = True
                                else:
                                    try:
                                        _open_detail_from_device_list(page, mon.name)
                                        opened_from_list = True
                                    except Exception:
                                        opened_from_list = False

                            if not opened_from_list:
                                # Refrescar el árbol en caso de que el DOM haya cambiado.
                                tree = _get_tree_root(page)
                                try:
                                    tree.wait_for(state="attached", timeout=20_000)
                                except Exception:
                                    pass

                                node = _find_monitor_node_with_scroll(page, tree, mon.name, max_steps=max_steps)
                                if node is None:
                                    try:
                                        _expand_energy_storage(page)
                                    except Exception:
                                        pass
                                    # Si expandimos, puede ayudar reiniciar hint de scroll
                                    try:
                                        _navhist.LAST_TREE_SCROLL_TOP = 0
                                    except Exception:
                                        pass
                                    node = _find_monitor_node_with_scroll(page, tree, mon.name, max_steps=max_steps)
                                if node is None:
                                    raise PlaywrightTimeoutError(f"Monitor no encontrado en árbol: {mon.name}")

                                try:
                                    content = node.locator(
                                        "xpath=ancestor::div[contains(@class,'el-tree-node__content')][1]"
                                    ).first
                                    content.scroll_into_view_if_needed(timeout=15_000)
                                    content.click(timeout=15_000)
                                except Exception:
                                    node.click(timeout=15_000, force=True)

                            t_select = time.perf_counter() - t1

                            # Recordar posición del scroll del árbol (reduce scroll scan tras resets)
                            if not opened_from_list:
                                try:
                                    scroll_el = _tree_get_scroll_el(tree)
                                    _navhist.LAST_TREE_SCROLL_TOP = int(
                                        _tree_scroll_state(page, scroll_el).get("top", 0) or 0
                                    )
                                except Exception:
                                    pass

                            # Abrir detalle; si no abre desde el árbol, fallback: tabla + search
                            t2 = time.perf_counter()
                            try:
                                page.locator("#maxSeld").wait_for(state="visible", timeout=8_000)
                            except Exception:
                                _return_to_device_list(page, inspection_url)
                                _open_detail_from_device_list(page, mon.name)
                                page.locator("#maxSeld").wait_for(state="visible", timeout=25_000)

                            t_detail = time.perf_counter() - t2

                            # Abrir Historial
                            t3 = time.perf_counter()
                            clicked = False
                            for _ in range(4):
                                if _click_first_fast(page, history_icon_selectors, timeout_ms=6_000):
                                    clicked = True
                                    break
                                page.wait_for_timeout(500)
                            if not clicked:
                                raise PlaywrightTimeoutError("No se encontró el icono de Historial")

                            t_history = time.perf_counter() - t3

                            # Esperar a que el panel de Historial esté realmente listo.
                            t4 = time.perf_counter()
                            ready = False
                            for sel in history_ready_selectors:
                                try:
                                    page.locator(sel).first.wait_for(state="visible", timeout=20_000)
                                    ready = True
                                    break
                                except Exception:
                                    continue
                            if not ready:
                                # Como fallback, esperar a headers típicos del historial.
                                _wait_history_headers(page, timeout_ms=20_000)
                            t_ready = time.perf_counter() - t4

                            # Resolver cuál de las tablas dentro de #maxSeld corresponde al Historial.
                            hist_table = _resolve_history_table_locator(page, base_sel=table_sel)
                            try:
                                hist_table.wait_for(state="visible", timeout=20_000)
                            except Exception:
                                pass

                            # Extracción primaria (rápida + AJAX-safe): esperar filas reales o empty estable sin spinner
                            t5 = time.perf_counter()
                            try:
                                start_ms = int(time.time() * 1000)
                                table_state = page.wait_for_function(
                                    """(startMs) => {
                                        const root = document.querySelector('#maxSeld');
                                        if (!root) return null;
                                        const tables = Array.from(root.querySelectorAll('div.el-table'));
                                        for (const t of tables) {
                                            const rows = t.querySelectorAll('.el-table__body-wrapper tbody tr, .el-table__fixed-body-wrapper tbody tr');
                                            for (const tr of rows) {
                                                if ((tr.innerText || '').trim()) return 'has_rows';
                                            }
                                        }
                                        const masks = Array.from(root.querySelectorAll('.el-loading-mask'));
                                        if (masks.some(m => m.offsetParent !== null)) return null;
                                        if (Date.now() - startMs < 4000) return null;
                                        for (const t of tables) {
                                            const empty = t.querySelector('.el-table__empty-block, .el-table__empty-text');
                                            if (empty && empty.offsetParent !== null) return 'empty';
                                        }
                                        return null;
                                    }""",
                                    arg=start_ms,
                                    timeout=15_000,
                                ).json_value()
                            except Exception:
                                table_state = "empty"

                            if table_state != "has_rows":
                                print(f"  NO DATA: {mon.name} (tabla vacía, sin reintentos)", flush=True)
                                filtered = {k: None for k in VALUES_COLUMNS_TO_EXTRACT}
                                last_err = None
                                break
                            # Reconstruir header_map por monitor (<5ms JS): Vue incrementa el-table_<N>_column_<M> en cada newDetail
                            elementui_header_map = _build_elementui_header_map(hist_table)
                            filtered = _extract_first_row_fixed_columns_elementui_cached(
                                page,
                                table=hist_table,
                                fixed_columns=VALUES_COLUMNS_TO_EXTRACT,
                                header_map=elementui_header_map,
                            )

                            # Sanity-check: si casi todo viene vacío, probablemente elegimos mal la tabla
                            # o el header_map quedó cacheado de otra vista. Recalcular 1 vez.
                            non_empty_now = sum(
                                1 for v in filtered.values() if v is not None and str(v).strip() != ""
                            )
                            # NUEVO: Si la tabla está vacía, registrar NO DATA y continuar sin reintentos
                            if non_empty_now == 0:
                                print(f"  NO DATA: {mon.name} (tabla vacía, sin reintentos)", flush=True)
                                filtered = {k: None for k in VALUES_COLUMNS_TO_EXTRACT}
                                last_err = None
                                break
                            if non_empty_now <= 2:
                                elementui_header_map = _build_elementui_header_map(hist_table)
                                filtered = _extract_first_row_fixed_columns_elementui_cached(
                                    page,
                                    table=hist_table,
                                    fixed_columns=VALUES_COLUMNS_TO_EXTRACT,
                                    header_map=elementui_header_map,
                                )
                            t_extract_fixed = time.perf_counter() - t5

                            # Fallback opcional: método antiguo (más lento) solo si faltan datos críticos.
                            row_data = {}
                            headers = []
                            row_timestamp_candidate = (filtered.get("Marca de Tiempo") or "").strip()
                            need_fallback = (not row_timestamp_candidate) or (non_empty_now < max(5, int(len(VALUES_COLUMNS_TO_EXTRACT) * 0.35)))

                            t_extract_fallback = 0.0
                            if need_fallback and not turbo:
                                t6 = time.perf_counter()
                                headers, row_data = _extract_first_row(
                                    page,
                                    table_sel=table_sel,
                                    header_sel=header_sel,
                                    row_sel=row_sel,
                                    cell_sel=cell_sel,
                                )
                                t_extract_fallback = time.perf_counter() - t6

                                filtered_from_row_data = _filter_row_to_fixed_columns(
                                    row_data,
                                    fixed_columns=VALUES_COLUMNS_TO_EXTRACT,
                                )
                                for k, v in filtered_from_row_data.items():
                                    if filtered.get(k) is None and v is not None and str(v).strip() != "":
                                        filtered[k] = v

                            t_extract = t_extract_fixed + t_extract_fallback

                            if profile:
                                dt_attempt = time.perf_counter() - t_attempt0
                                extra = ""
                                if t_extract_fallback > 0:
                                    extra = f" | fallback_extract={t_extract_fallback:.1f}s"
                                print(
                                    "  PERF"
                                    + f" | select_tree={t_select:.1f}s"
                                    + f" | load_detail={t_detail:.1f}s"
                                    + f" | click_history={t_history:.1f}s"
                                    + f" | wait_ready={t_ready:.1f}s"
                                    + f" | extract_fixed={t_extract_fixed:.1f}s"
                                    + extra
                                    + f" | attempt_total={dt_attempt:.1f}s",
                                    flush=True,
                                )

                            # Si llegamos acá, el intento fue exitoso.
                            last_err = None
                            break
                        except Exception as e:
                            last_err = e
                            if turbo and attempt < max_attempts:
                                print(f"  WARN: fallo intento {attempt}/{max_attempts}: {e} -> reset y reintento", flush=True)
                                continue
                            raise

                    if last_err is not None:
                        raise last_err

                    captured_at = _utc_now_iso()
                    row_timestamp = (filtered.get("Marca de Tiempo") or "").strip() or None
                    if not row_timestamp:
                        # Si existe una cabecera que parezca timestamp, usamos su valor.
                        for k in list(row_data.keys()):
                            if k.strip().lower() in {"timestamp", "time", "datetime", "date", "marca de tiempo"}:
                                row_timestamp = row_data.get(k) or None
                                break

                    # Asegurar que la columna "Marca de Tiempo" quede poblada.
                    if (
                        filtered.get("Marca de Tiempo") is None
                        or str(filtered.get("Marca de Tiempo") or "").strip() == ""
                    ) and row_timestamp:
                        filtered["Marca de Tiempo"] = row_timestamp

                    columns_map = _upsert_meta_columns(
                        conn,
                        table_name=table_name,
                        header_texts=VALUES_COLUMNS_TO_EXTRACT,
                    )
                    ensure_monitor_table(conn, table_name=table_name, column_names=list(columns_map.values()))
                    _upsert_meta_monitor(
                        conn,
                        monitor_key=mon_key,
                        monitor_name=mon.name,
                        table_name=table_name,
                        seen_at=captured_at,
                    )
                    non_empty = sum(1 for v in filtered.values() if v is not None and str(v).strip() != "")
                    _insert_row(
                        conn,
                        table_name=table_name,
                        captured_at=captured_at,
                        row_timestamp=row_timestamp,
                        columns=columns_map,
                        values_by_header={k: ("" if v is None else str(v)) for k, v in filtered.items()},
                        monitor_key=mon_key,
                        monitor_name=mon.name,
                        has_valid_data=(non_empty > 0),
                    )
                    conn.commit()

                    # Confirmación + métrica de completitud
                    if non_empty > 0:
                        ok_count += 1
                    else:
                        no_data_count += 1
                    consecutive_errors = 0
                    try:
                        from providers.system_logger import log_sys_event
                        if non_empty > 0:
                            log_sys_event(
                                "INFO",
                                "SCRAPER",
                                f"[OK] Values {idx}/{len(monitors)}: {mon.name} | Tabla: {table_name} | Update: {row_timestamp or ''}",
                            )
                        else:
                            log_sys_event(
                                "WARNING",
                                "SCRAPER",
                                f"[NO_DATA] Values {idx}/{len(monitors)}: {mon.name} | Tabla vacía",
                            )
                    except Exception:
                        pass
                    print(
                        "  Dato enviado correctamente a la Base de datos"
                        + f" | tabla={table_name}"
                        + f" | marca_de_tiempo={(row_timestamp or '')}"
                        + f" | columnas_no_vacias={non_empty}/{len(VALUES_COLUMNS_TO_EXTRACT)}",
                        flush=True,
                    )

                    # Volver a lista/árbol (debe ser recuperable: el dato ya se insertó)
                    try:
                        if use_device_list:
                            _return_to_device_list(page, inspection_url, require_search_input=True)
                        elif turbo:
                            _return_to_device_list(page, inspection_url, require_search_input=False)
                            try:
                                _ensure_energy_storage_tree_open(page, wait_monitors=False)
                            except Exception:
                                pass
                            tree = _get_tree_root(page)
                            tree.wait_for(state="attached", timeout=30_000)
                        else:
                            tree = _reset_to_inspection_for_next(page, inspection_url)
                    except Exception as e:
                        # Recuperación: volver a la lista/árbol para dejar listo el siguiente monitor
                        print(f"  WARN: no se pudo volver a lista/árbol: {e} -> reset", flush=True)
                        try:
                            _return_to_device_list(page, inspection_url, require_search_input=use_device_list)
                        except Exception:
                            pass

                    dt = time.perf_counter() - t0
                    print(f"  Tiempo monitor: {dt:.1f}s", flush=True)
                except Exception as exc:
                    conn.rollback()
                    err_count += 1
                    consecutive_errors += 1
                    err_msg_raw = str(exc) or ""
                    err_first = err_msg_raw.splitlines()[0] if err_msg_raw else ""
                    err_summary = f"{type(exc).__name__}: {err_first}"[:240]
                    log.fail(f"[{idx}/{len(monitors)}] {mon.name} -> {err_summary} (url={page.url})")
                    try:
                        from providers.system_logger import log_sys_event
                        log_sys_event(
                            "ERROR",
                            "SCRAPER",
                            f"[ERROR] Values {idx}/{len(monitors)}: {mon.name} | {err_summary}",
                        )
                    except Exception:
                        pass
                    dump_debug(page, debug_dir, f"{safe_identifier(mon.name)}-error")
                    print(f"  ERROR: {err_summary} | ver artifacts en {debug_dir}", flush=True)
                    # Preparar el contexto para que el siguiente monitor no herede una vista rota.
                    try:
                        if _is_login_screen(page, values_sel_pass()) or consecutive_errors >= 3:
                            page.goto(inspection_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
                            values_login_if_needed(page, context=context, base_dir=base_dir, log=log)
                            _return_to_device_list(page, inspection_url, require_search_input=use_device_list)
                            try:
                                _ensure_energy_storage_tree_open(page, wait_monitors=False)
                            except Exception:
                                pass
                            consecutive_errors = 0
                        elif use_device_list:
                            _return_to_device_list(page, inspection_url, require_search_input=True)
                        else:
                            tree = _reset_to_inspection_for_next(page, inspection_url)
                    except Exception:
                        try:
                            page.goto(inspection_url, wait_until="domcontentloaded", timeout=60_000)
                            if not use_device_list:
                                tree = _get_tree_root(page)
                        except Exception:
                            pass
                    continue

            log.ok(
                f"Resumen Values: ok={ok_count}, sin_datos={no_data_count}, "
                f"errores={err_count} de {len(monitors)}"
            )

        except Exception as fatal_exc:
            dump_debug(page, debug_dir, "scrape-fatal-error")
            log.fail(f"Error fatal en Values scrape: {type(fatal_exc).__name__}: {fatal_exc} (url={page.url})")
            raise

        finally:
            context.close()
            browser.close()
            conn.close()

    # 1) Envío de copia a Supabase en bloque de alta velocidad (plantas + dispositivos + telemetría)
    if _PENDING_VALUES_PLANTS or _PENDING_VALUES_DEVICES or _PENDING_VALUES_TELEMETRY:
        try:
            from providers.supabase_client import (
                save_devices_batch,
                save_plants_batch,
                save_telemetry_readings_batch,
            )
            log.step("Iniciando sincronización masiva con Supabase...")
            if _PENDING_VALUES_PLANTS:
                save_plants_batch(_PENDING_VALUES_PLANTS)
            if _PENDING_VALUES_DEVICES:
                save_devices_batch(_PENDING_VALUES_DEVICES)
            if _PENDING_VALUES_TELEMETRY:
                inserted = save_telemetry_readings_batch(_PENDING_VALUES_TELEMETRY)
                log.ok(f"Sincronización masiva Supabase completada ({inserted} lecturas)")
            else:
                log.ok("Sincronización Supabase completada (0 lecturas con datos)")
        except Exception as ex:
            log.warn(f"Error en sincronización masiva Supabase: {ex}")
        _PENDING_VALUES_PLANTS.clear()
        _PENDING_VALUES_DEVICES.clear()
        _PENDING_VALUES_TELEMETRY.clear()

    update_sync_status("values", len(monitors), len(monitors), "completed", base_dir)

    # 2) Reporte Excel Local solo si no es gestionado por _waiter de WebUI
    if not os.getenv("WEBUI_MANAGED_JOB"):
        try:
            from webui_server import _generate_or_update_report, _current_slot
            curr_slot = _current_slot()
            if curr_slot:
                _generate_or_update_report(slot=curr_slot)
                print(f"[OK] Reporte Excel actualizado automáticamente para el turno: {curr_slot}", flush=True)
        except Exception as ex:
            print(f"[INFO] Aviso actualizando reporte Excel local: {ex}", flush=True)

    print("OK")


if __name__ == "__main__":
    main()
