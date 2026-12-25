# Programa hecho por Duvelis Huiza modificada por Lic. Luis G.
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hmac
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import sys
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from dataclasses import field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import openpyxl

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "webui"
STORAGE_DIR = BASE_DIR / "storage"

try:
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=BASE_DIR / ".env")
except ImportError:
    pass

REPORTS_DIR = STORAGE_DIR / "reports"
REPORT_TEMPLATE = BASE_DIR / "Monitores_Electricos_20260308_1924.xlsx"
REPORT_FILENAME = "Reporte Voltguard.xlsx"
REPORT_PATH = REPORTS_DIR / REPORT_FILENAME
REPORT_META_PATH = REPORTS_DIR / "Reporte Voltguard.meta.json"

# Algunos navegadores/túneles pueden repetir el GET de descarga (reintentos, range, etc.).
# Usamos un rid (request id) enviado por la UI para que por 1 clic solo se cree 1 copia.
_recent_export_rids: dict[str, float] = {}

_report_lock = threading.Lock()
_report_reset_thread_started = False


def _dotenv_defines(key: str) -> bool:
    """Devuelve True si el archivo .env contiene una asignación para `key`.

    Los scrapers usan `load_dotenv(..., override=False)`, por lo que si WebUI
    inyecta una variable en `env`, esa variable le gana a .env.

    Esta función permite poner defaults desde WebUI sin pisar lo que el usuario
    configuró explícitamente en .env.
    """

    try:
        env_path = BASE_DIR / ".env"
        if not env_path.exists():
            return False
        for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].lstrip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key and v.strip().strip('"').strip("'") != "":
                return True
    except Exception:
        return False
    return False


PROVIDERS: dict[str, dict[str, str]] = {
    "growatt": {
        "label": "Growatt",
        "script": "growatt_scrape_dashboard.py",
        "log": "webui-growatt.log",
    },
    "shinemonitor": {
        "label": "ShineMonitor",
        "script": "shinemonitor_scrape_voltage.py",
        "log": "webui-shinemonitor.log",
    },
    "values": {
        "label": "Values",
        "script": "values_scrape_voltage.py",
        "log": "webui-values.log",
    },
}


@dataclass
class Job:
    provider: str
    started_at: float
    log_path: Path
    baseline_max_id: dict[str, int] | None
    pid: int | None = None
    exit_code: int | None = None
    running: bool = False
    stop_requested: bool = False
    stop_requested_at: float | None = None
    ended_at: float | None = None
    # Estado para métricas de red (cuadrícula / plantas-hora)
    log_parse_pos: int = 0
    seen_plant_events: set[str] = field(default_factory=set)
    grid_parse_pos: int = 0
    grid_targets: list[str] = field(default_factory=list)
    grid_status: dict[str, str] = field(default_factory=dict)
    grid_current: str | None = None


_jobs_lock = threading.Lock()
_jobs: dict[str, Job] = {}
_procs: dict[str, subprocess.Popen[str]] = {}
_log_base_pos: dict[str, int] = {}


def _other_running_providers(current: str | None = None) -> list[str]:
    with _jobs_lock:
        running = [k for k, j in _jobs.items() if j.running and (current is None or k != current)]
    return running


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: Any) -> None:
    try:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
    except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
        pass


def _read_body_json(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length") or "0")
    raw = handler.rfile.read(length) if length else b"{}"
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}


def _ensure_storage() -> None:
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)


def _ensure_reports_dir() -> None:
    _ensure_storage()
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)


def _norm_key(s: str) -> str:
    s = (s or "").strip().lower()
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _canonical_slot(slot: str) -> str:
    s = _norm_key(slot)
    if s in ("medianoche", "media noche", "midnight"):
        return "medianoche"
    if s in ("manana", "mañana", "morning"):
        return "manana"
    if s in ("mediodia", "medio dia", "medio dia ", "noon", "medio"):
        return "mediodia"
    if s in ("tarde", "afternoon"):
        return "tarde"
    return ""


def _current_slot() -> str:
    now_local = datetime.now()
    try:
        from zoneinfo import ZoneInfo
        now_local = datetime.now(ZoneInfo("America/Caracas"))
    except Exception:
        pass
    total_mins = now_local.hour * 60 + now_local.minute
    # Mañana: 05:00 - 10:00 (300 - 600 min; margen hasta 11:29 antes de Mediodía)
    if 300 <= total_mins < 690:
        return "manana"
    # Mediodía: 11:30 - 16:00 (690 - 960 min; margen hasta 16:59 antes de Tarde)
    elif 690 <= total_mins < 1020:
        return "mediodia"
    elif 1020 <= total_mins < 1380:
        return "tarde"
    return "medianoche"


def _slot_for_timestamp(ts: Any) -> str | None:
    if not ts:
        return None
    s = str(ts).strip()
    if not s or s in ("SIN DATOS", "NO_DATA", "Online", "Offline", "None", "null", "none"):
        return None
    m = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if not m:
        return None
    try:
        h, minute = int(m.group(1)), int(m.group(2))
        if "Z" in s or "+00" in s:
            h = (h - 4) % 24
        total_mins = h * 60 + minute
        if 300 <= total_mins < 690:
            return "manana" if total_mins < 660 else "mediodia"
        elif 690 <= total_mins < 1020:
            return "mediodia" if total_mins <= 990 else "tarde"
        elif 1020 <= total_mins < 1380:
            return "tarde"
        return "medianoche"
    except Exception:
        return None


def _is_today(val: Any) -> bool:
    if not val:
        return False

    now_local = datetime.now()
    now_utc = datetime.now(timezone.utc)
    allowed_dates = {
        now_local.strftime("%Y-%m-%d"),
        now_local.strftime("%d-%m-%Y"),
        now_local.strftime("%d/%m/%Y"),
        now_local.strftime("%Y/%m/%d"),
        now_utc.strftime("%Y-%m-%d"),
        now_utc.strftime("%d-%m-%Y"),
        now_utc.strftime("%d/%m/%Y"),
        now_utc.strftime("%Y/%m/%d"),
    }
    try:
        from zoneinfo import ZoneInfo
        caracas_now = datetime.now(ZoneInfo("America/Caracas"))
        allowed_dates.add(caracas_now.strftime("%Y-%m-%d"))
        allowed_dates.add(caracas_now.strftime("%d-%m-%Y"))
        allowed_dates.add(caracas_now.strftime("%d/%m/%Y"))
        allowed_dates.add(caracas_now.strftime("%Y/%m/%d"))
    except Exception:
        pass

    if hasattr(val, "strftime"):
        try:
            return val.strftime("%Y-%m-%d") in allowed_dates or val.strftime("%d-%m-%Y") in allowed_dates
        except Exception:
            pass

    s = str(val).strip()
    if not s or s in ("NO_DATA", "NO_TABLE", "NO_TAB", "NO_INVERTER", "SIN DATOS"):
        return False

    match_iso = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", s)
    if match_iso and match_iso.group(1) in allowed_dates:
        return True

    match_lat = re.search(r"\b(\d{2}-\d{2}-\d{4})\b", s)
    if match_lat and match_lat.group(1) in allowed_dates:
        return True

    for d in allowed_dates:
        if d in s:
            return True

    return False


def _is_db_row_from_today(row_dict: dict[str, Any]) -> bool:
    if not row_dict:
        return False

    for k in ("captured_at", "inserted_at"):
        val = row_dict.get(k)
        if val and _is_today(val):
            return True

    for k in ("update_time", "row_timestamp", "Timestamp", "timestamp"):
        val = row_dict.get(k)
        if val and _is_today(val):
            return True

    return False



def _safe_report_path(file_name: str) -> Path | None:
    """Resuelve un archivo dentro de storage/reports de forma segura.

    Solo permite nombres base (sin carpetas) y extensión .xlsx.
    """

    try:
        name = str(file_name or "").strip()
    except Exception:
        return None
    if not name:
        return None
    if name != Path(name).name:
        return None
    if not name.lower().endswith(".xlsx"):
        return None

    _ensure_reports_dir()
    base = REPORTS_DIR.resolve()
    p = (REPORTS_DIR / name).resolve()
    try:
        if base not in p.parents:
            return None
    except Exception:
        return None
    return p


def _report_history_list() -> list[dict[str, Any]]:
    _ensure_reports_dir()
    items: list[dict[str, Any]] = []
    try:
        for p in REPORTS_DIR.glob("*.xlsx"):
            # El historial debe representar descargas/exportaciones (copias timestamped),
            # no el reporte persistente "actual".
            if p.name == REPORT_FILENAME:
                continue
            try:
                st = p.stat()
                items.append(
                    {
                        "name": p.name,
                        "size": int(st.st_size),
                        "mtime": float(st.st_mtime),
                        "is_current": False,
                    }
                )
            except Exception:
                continue
    except Exception:
        return []
    items.sort(key=lambda x: (-(x.get("mtime") or 0.0), _norm_key(x.get("name") or "")))
    return items


def _report_history_copy_from_current(*, slot: str) -> Path | None:
    """Crea una copia timestamped del reporte persistente en storage/reports."""

    try:
        _ensure_reports_dir()
        if not REPORT_PATH.exists():
            return None
        slot_c = _canonical_slot(slot)
        slot_names_map = {
            "manana": "Mañana",
            "mediodia": "Medio Dia",
            "tarde": "Tarde",
            "medianoche": "MediaNoche",
        }
        slot_name = slot_names_map.get(slot_c, "Reporte")
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_name = f"Reporte de Monitores_{slot_name}_{ts}.xlsx"
        out_path = REPORTS_DIR / out_name
        i = 2
        while out_path.exists():
            out_name = f"Reporte de Monitores_{slot_name}_{ts}_{i}.xlsx"
            out_path = REPORTS_DIR / out_name
            i += 1
        shutil.copy2(REPORT_PATH, out_path)

        # Subir copia a Supabase Storage (si está configurado)
        try:
            from providers.supabase_client import get_supabase
            sb = get_supabase()
            if sb.is_enabled():
                sb.upload_report_file(out_path, out_name)
                sb.upload_report_file(REPORT_PATH, REPORT_FILENAME)
        except Exception:
            pass
            
        return out_path
    except Exception:
        return None



def _export_rid_seen(rid: str) -> bool:
    """True si el rid ya se procesó recientemente (ventana corta)."""

    rid = (rid or "").strip()
    if not rid:
        return False
    now = time.time()
    # limpieza de rids antiguos
    try:
        ttl = 10 * 60.0
        for k, t in list(_recent_export_rids.items()):
            if (now - float(t)) > ttl:
                _recent_export_rids.pop(k, None)
    except Exception:
        pass
    return rid in _recent_export_rids


def _export_rid_mark(rid: str) -> None:
    rid = (rid or "").strip()
    if not rid:
        return
    _recent_export_rids[rid] = time.time()


def _report_meta_load() -> dict[str, Any]:
    try:
        if REPORT_META_PATH.exists():
            return json.loads(REPORT_META_PATH.read_text(encoding="utf-8", errors="ignore") or "{}")
    except Exception:
        return {}
    return {}


def _report_meta_save(meta: dict[str, Any]) -> None:
    try:
        _ensure_reports_dir()
        REPORT_META_PATH.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    except Exception:
        return


def _report_status() -> dict[str, Any]:
    meta = _report_meta_load()
    exists = REPORT_PATH.exists()
    updated_at = None
    try:
        if exists:
            updated_at = REPORT_PATH.stat().st_mtime
    except Exception:
        updated_at = None
    return {
        "exists": bool(exists),
        "filename": REPORT_FILENAME,
        "updated_at": updated_at,
        "last_slot": meta.get("last_slot"),
        "cleared_at": meta.get("cleared_at"),
    }


def _load_values_name_to_table() -> dict[str, str]:
    db_name = _provider_db_name("values")
    dbs = {d["name"] for d in _list_sqlite_files()}
    if not db_name or db_name not in dbs:
        return {}
    out: dict[str, str] = {}
    try:
        conn = _sqlite_open_by_name(db_name)
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(meta_monitors)").fetchall()]
            cols_l = {c.lower(): c for c in cols}
            name_col = cols_l.get("name") or cols_l.get("monitor_name") or cols_l.get("label")
            table_col = cols_l.get("table_name") or cols_l.get("table")
            if name_col and table_col:
                rows = conn.execute(f"SELECT {name_col}, {table_col} FROM meta_monitors").fetchall()
                for n, t in rows:
                    if n and t:
                        out[_norm_key(str(n))] = str(t)
        finally:
            conn.close()
    except Exception:
        return {}
    return out


def _load_shinemonitor_name_to_plant() -> dict[str, str]:
    path = STORAGE_DIR / "shinemonitor-plants.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore") or "{}")
        plants = data.get("plants") or []
        out: dict[str, str] = {}
        if isinstance(plants, list):
            for p in plants:
                name = str((p or {}).get("name") or "").strip()
                pid = str((p or {}).get("plant_id") or "").strip()
                if name and pid:
                    out[_norm_key(name)] = pid
        return out
    except Exception:
        return {}


def _load_growatt_name_to_table() -> dict[str, str]:
    # Growatt no tiene meta; mapeamos por nombre aproximado en el nombre de la tabla.
    path = STORAGE_DIR / "growatt-plants.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore") or "{}")
        plants = data.get("dropdown_plants") or []
    except Exception:
        plants = []

    db_name = _provider_db_name("growatt")
    dbs = {d["name"] for d in _list_sqlite_files()}
    if not db_name or db_name not in dbs:
        return {}

    tables: list[str] = []
    try:
        conn = _sqlite_open_by_name(db_name)
        try:
            tables = [t for t in _sqlite_tables(conn) if t.startswith("g_")]
        finally:
            conn.close()
    except Exception:
        tables = []

    out: dict[str, str] = {}
    for p in (plants or []):
        try:
            name = str((p or {}).get("name") or "").strip()
        except Exception:
            name = ""
        if not name:
            continue
        nk = _norm_key(name)
        # best: tabla que contenga todas las palabras del nombre
        words = [w for w in nk.split() if w]
        best = None
        best_score = -1
        for t in tables:
            tn = _norm_key(t.replace("_", " "))
            score = sum(1 for w in words if w in tn)
            if score > best_score:
                best_score = score
                best = t
        if best and best_score >= max(1, len(words) // 2):
            out[nk] = best
    return out


def _sqlite_latest_row(conn: sqlite3.Connection, table: str) -> dict[str, Any] | None:
    try:
        cur = conn.execute(f'SELECT * FROM "{table}" ORDER BY id DESC LIMIT 1')
        row = cur.fetchone()
        if not row:
            return None
        cols = [d[0] for d in (cur.description or [])]
        return {cols[i]: row[i] for i in range(len(cols))}
    except Exception:
        return None


def _sqlite_latest_ok_row(conn: sqlite3.Connection, table: str) -> dict[str, Any] | None:
    """Devuelve la fila más reciente con status='OK' si existe esa columna.

    Si la tabla no tiene columna status o la query falla, vuelve al latest row normal.
    """

    try:
        cur = conn.execute(f"SELECT * FROM \"{table}\" WHERE status='OK' ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
        if not row:
            return None
        cols = [d[0] for d in (cur.description or [])]
        return {cols[i]: row[i] for i in range(len(cols))}
    except Exception:
        return _sqlite_latest_row(conn, table)


def _format_short_timestamp(val: Any) -> str:
    """Convierte un timestamp ISO (ej: 2026-08-07T20:04:28.287599+00:00) a fecha corta: DD-MM-YYYY HH:MM:SS.

    Si ya es fecha corta o status especial ('NO_DATA', etc.), se retorna tal cual.
    """
    if val is None:
        return ""
    s = str(val).strip()
    if not s or s.upper() in ("NO_DATA", "NO_TABLE", "NO_TAB", "NO_INVERTER", "ERROR", "ONLINE", "OFFLINE"):
        return s

    try:
        if "T" in s:
            s_clean = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(s_clean)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone(timedelta(hours=-4)))
            return dt.strftime("%d-%m-%Y %H:%M:%S")
    except Exception:
        pass

    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})(?::(\d{2}))?", s)
    if m:
        year, month, day, hour, minute, second = m.groups()
        sec = second or "00"
        return f"{day}-{month}-{year} {hour}:{minute}:{sec}"

    return s


def _is_offgrid_status(val: Any) -> bool:
    if not val:
        return False
    s = str(val).strip().lower()
    return "offgrid" in s or "off-grid" in s or "off grid" in s or "offline" in s or "desconectado" in s


def _apply_row_fill_if_offgrid(ws: Any, r: int, num_cols: int, status_str: Any = "") -> None:
    if _is_offgrid_status(status_str):
        try:
            from openpyxl.styles import PatternFill
            yellow_fill = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
            for c in range(1, num_cols + 1):
                ws.cell(r, c).fill = yellow_fill
        except Exception:
            pass


_SUPA_RAW_ROWS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def _fetch_supabase_raw_rows(provider: str, limit: int = 2500) -> list[dict[str, Any]]:
    now_ts = time.time()
    cached = _SUPA_RAW_ROWS_CACHE.get(provider)
    if cached and (now_ts - cached[0]) < 20.0:
        return cached[1]
    from providers.supabase_client import get_supabase, log_supabase_activity
    sb = get_supabase()
    if not sb.is_enabled():
        return []
    import ssl, urllib.request
    url = f"{sb.url.rstrip('/')}/rest/v1/telemetry_readings?select=provider,device_key,update_time,status,metrics,inserted_at&provider=eq.{provider}&order=inserted_at.desc&limit={limit}"
    headers = {
        "apikey": sb.key,
        "Authorization": f"Bearer {sb.key}",
    }
    req = urllib.request.Request(url, headers=headers)
    ctx = ssl._create_unverified_context()
    with urllib.request.urlopen(req, timeout=8, context=ctx) as resp:
        rows = json.loads(resp.read().decode("utf-8"))
    _SUPA_RAW_ROWS_CACHE[provider] = (now_ts, rows)
    log_supabase_activity("fetch_telemetry", "success", f"Descargadas {len(rows)} lecturas de telemetría de {provider}", "webui")
    return rows


def _fetch_supabase_telemetry_map(provider: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    try:
        rows = _fetch_supabase_raw_rows(provider, limit=2500)
        if True:
            for r in rows:
                dev_k = str(r.get("device_key") or "").strip()
                m = dict(r.get("metrics") or {})
                ts_raw = str(r.get("update_time") or r.get("inserted_at") or "").strip()
                ins_raw = str(r.get("inserted_at") or "").strip()
                ts = _format_short_timestamp(ts_raw)
                st = str(r.get("status") or "").strip()
                m["Timestamp"] = ts
                m["update_time"] = ts
                m["timestamp"] = ts
                m["captured_at"] = _format_short_timestamp(ins_raw) if ins_raw else ts
                m["inserted_at"] = ins_raw or ts
                m["status"] = st
                m["connection_status"] = st

                raw_key = dev_k.split("__")[0].strip() if "__" in dev_k else dev_k
                clean_name = dev_k.split("__")[-1].strip() if "__" in dev_k else ""
                p_name = str(m.get("plant_name") or "").strip()
                d_serial = str(m.get("device_serial") or "").strip()
                tbl_name = str(r.get("table_name") or m.get("table_name") or "").strip()
                combo1 = f"{p_name} {d_serial}".strip() if (p_name and d_serial) else ""
                combo2 = f"{clean_name} {d_serial}".strip() if (clean_name and d_serial) else ""

                keys_to_index = [
                    dev_k,
                    raw_key,
                    clean_name,
                    combo1,
                    combo2,
                    p_name,
                    d_serial,
                    tbl_name,
                    m.get("plant_id"),
                    m.get("device_name"),
                    m.get("monitor_name"),
                ]
                for k in keys_to_index:
                    if k:
                        nk = _norm_key(str(k))
                        if nk and nk not in out:
                            out[nk] = m

    except Exception as exc:
        try:
            from providers.supabase_client import log_supabase_activity
            log_supabase_activity("fetch_telemetry", "error", f"Error consultando telemetría de {provider}: {exc}", "webui")
        except Exception:
            pass
    return out


def _fetch_supabase_telemetry_by_slot_map(provider: str) -> dict[tuple[str, str], dict[str, Any]]:
    out: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        rows = _fetch_supabase_raw_rows(provider, limit=2500)
        if True:
            for r in rows:
                upd_raw = str(r.get("update_time") or "").strip()
                ins_raw = str(r.get("inserted_at") or "").strip()
                ts_raw = upd_raw or ins_raw
                if not ts_raw or (not _is_today(upd_raw) and not _is_today(ins_raw)):
                    continue

                candidate_slots: list[str] = []
                for cand_ts in (upd_raw, ins_raw):
                    if cand_ts and _is_today(cand_ts):
                        cs = _slot_for_timestamp(cand_ts)
                        if cs and cs not in candidate_slots:
                            candidate_slots.append(cs)
                if not candidate_slots:
                    continue

                dev_k = str(r.get("device_key") or "").strip()
                m = dict(r.get("metrics") or {})
                display_ts_raw = upd_raw if _is_today(upd_raw) else (ins_raw or upd_raw)
                ts = _format_short_timestamp(display_ts_raw)
                st = str(r.get("status") or "").strip()
                m["Timestamp"] = ts
                m["update_time"] = ts
                m["timestamp"] = ts
                m["inserted_at"] = ins_raw or ts
                m["status"] = st
                m["connection_status"] = st

                raw_key = dev_k.split("__")[0].strip() if "__" in dev_k else dev_k
                clean_name = dev_k.split("__")[-1].strip() if "__" in dev_k else ""
                p_name = str(m.get("plant_name") or "").strip()
                d_serial = str(m.get("device_serial") or "").strip()
                tbl_name = str(r.get("table_name") or m.get("table_name") or "").strip()
                clean_tbl = tbl_name[2:] if tbl_name.startswith(("g_", "m_")) else tbl_name
                clean_tbl = re.sub(r"_[0-9a-fA-F]{8}$", "", clean_tbl).replace("_", " ").strip()
                combo1 = f"{p_name} {d_serial}".strip() if (p_name and d_serial) else ""
                combo2 = f"{clean_name} {d_serial}".strip() if (clean_name and d_serial) else ""

                keys_to_index = [
                    dev_k,
                    raw_key,
                    clean_name,
                    combo1,
                    combo2,
                    p_name,
                    d_serial,
                    tbl_name,
                    clean_tbl,
                    m.get("plant_id"),
                    m.get("device_name"),
                    m.get("monitor_name"),
                ]
                for s_name in candidate_slots:
                    for k in keys_to_index:
                        if k:
                            nk = _norm_key(str(k))
                            if nk and (nk, s_name) not in out:
                                out[(nk, s_name)] = m
    except Exception:
        pass
    return out


def _sheet_is_row_slot_layout(ws) -> bool:
    try:
        a1 = ws.cell(1, 1).value
        b1 = ws.cell(1, 2).value
        if not isinstance(a1, str) or not isinstance(b1, str):
            return False
        return _norm_key(a1) in ("nodo", "node") and _norm_key(b1) in ("hora", "hour")
    except Exception:
        return False


def _slot_label_excel(slot: str) -> str:
    slot = _canonical_slot(slot)
    if slot == "medianoche":
        return "Media Noche"
    if slot == "manana":
        return "Mañana"
    if slot == "mediodia":
        return "Medio Dia"
    if slot == "tarde":
        return "Tarde"
    return ""


def _style_report_sheet(ws) -> None:
    """Aplica estilo al reporte sin cambiar datos/columnas.

    Reglas solicitadas:
    - Solo encabezados y celdas de nombre (planta/monitor/dispositivo) en azul oscuro.
    - Todo el cuerpo en blanco.
    - Separadores (fila vacía entre bloques) en gris intermedio.
    """

    try:
        ws.sheet_view.showGridLines = False
    except Exception:
        pass

    max_row = int(getattr(ws, "max_row", 0) or 0)
    max_col = int(getattr(ws, "max_column", 0) or 0)
    if max_row < 1 or max_col < 1:
        return

    # Paleta
    c_blue = "12324A"  # azul oscuro para encabezados/nombres
    c_white = "FFFFFF"  # cuerpo blanco
    c_sep = "B8C0CC"  # gris intermedio separadores
    c_border = "D0D5DD"  # borde gris claro
    c_text = "1F2937"  # texto oscuro
    c_muted = "6B7280"  # texto gris
    c_text_on_blue = "E8EEFF"  # texto claro sobre azul

    fill_body = openpyxl.styles.PatternFill("solid", fgColor=c_white)
    fill_header = openpyxl.styles.PatternFill("solid", fgColor=c_blue)
    fill_name = openpyxl.styles.PatternFill("solid", fgColor=c_blue)
    fill_sep = openpyxl.styles.PatternFill("solid", fgColor=c_sep)

    font_header = openpyxl.styles.Font(bold=True, color=c_text_on_blue)
    font_text = openpyxl.styles.Font(bold=False, color=c_text)
    font_muted = openpyxl.styles.Font(bold=False, color=c_muted)
    font_name = openpyxl.styles.Font(bold=True, color=c_text_on_blue)

    align_center = openpyxl.styles.Alignment(horizontal="center", vertical="center")
    align_left = openpyxl.styles.Alignment(horizontal="left", vertical="center")
    align_right = openpyxl.styles.Alignment(horizontal="right", vertical="center")

    thin = openpyxl.styles.Side(style="thin", color=c_border)
    med = openpyxl.styles.Side(style="medium", color=c_border)

    def border_all(*, top=thin, bottom=thin, left=thin, right=thin):
        return openpyxl.styles.Border(top=top, bottom=bottom, left=left, right=right)

    border_none = openpyxl.styles.Border()

    # Detectar columnas clave por header
    header_vals = []
    for c in range(1, max_col + 1):
        v = ws.cell(1, c).value
        header_vals.append(str(v).strip() if v is not None else "")

    def find_col(name: str) -> int | None:
        nn = _norm_key(name)
        for i, h in enumerate(header_vals, start=1):
            if _norm_key(h) == nn:
                return i
        return None

    col_hora = find_col("Hora")
    col_ts = find_col("Timestamp")
    col_plant = find_col("plant_name")
    col_device = find_col("device_name")
    col_monitor = find_col("monitor_name")
    name_cols = [c for c in (col_plant, col_device, col_monitor) if c]
    col_name = name_cols[0] if name_cols else None

    # Set background general + header
    try:
        ws.row_dimensions[1].height = 22
    except Exception:
        pass

    for c in range(1, max_col + 1):
        cell = ws.cell(1, c)
        cell.fill = fill_header
        cell.font = font_header
        cell.alignment = align_center
        cell.border = border_all(bottom=med)

    # Filas separadoras (vacías): renderizar como espacio
    sep_rows: set[int] = set()
    for r in range(2, max_row + 1):
        any_value = False
        for c in range(1, max_col + 1):
            v = ws.cell(r, c).value
            if v is None:
                continue
            if isinstance(v, str) and not v.strip():
                continue
            any_value = True
            break
        if not any_value:
            sep_rows.add(r)

    # Body
    for r in range(2, max_row + 1):
        try:
            ws.row_dimensions[r].height = 8 if r in sep_rows else 18
        except Exception:
            pass
        for c in range(1, max_col + 1):
            cell = ws.cell(r, c)
            if r in sep_rows:
                cell.fill = fill_sep
                cell.border = border_none
                continue

            cell.border = border_all()

            # Nombres (planta/monitor/dispositivo) en azul oscuro
            if c in name_cols:
                cell.fill = fill_name
                cell.font = font_name
                cell.alignment = align_left
                continue

            # Resto del cuerpo: blanco
            cell.fill = fill_body
            if col_hora and c == col_hora:
                cell.font = font_muted
                cell.alignment = align_center
            elif col_ts and c == col_ts:
                cell.font = font_text
                cell.alignment = align_center
            else:
                v = cell.value
                if isinstance(v, (int, float)):
                    cell.font = font_text
                    cell.alignment = align_right
                else:
                    cell.font = font_text
                    cell.alignment = align_center

    # Bloques: reforzar borde superior/inferior detectando grupos por Hora
    if col_hora:
        def _slot_of(v: Any) -> str:
            return _canonical_slot(str(v)) if isinstance(v, str) else ""

        r = 2
        while r <= max_row:
            if r in sep_rows:
                r += 1
                continue
            if _slot_of(ws.cell(r, col_hora).value) != "medianoche":
                r += 1
                continue
            s1 = _slot_of(ws.cell(r + 1, col_hora).value) if r + 1 <= max_row else ""
            s2 = _slot_of(ws.cell(r + 2, col_hora).value) if r + 2 <= max_row else ""
            s3 = _slot_of(ws.cell(r + 3, col_hora).value) if r + 3 <= max_row else ""
            if (s1, s2, s3) != ("manana", "mediodia", "tarde"):
                r += 1
                continue

            start_r = r
            end_r = r + 3
            for c in range(1, max_col + 1):
                top_cell = ws.cell(start_r, c)
                bot_cell = ws.cell(end_r, c)
                try:
                    top_cell.border = border_all(top=med, bottom=top_cell.border.bottom, left=top_cell.border.left, right=top_cell.border.right)
                except Exception:
                    top_cell.border = border_all(top=med)
                try:
                    bot_cell.border = border_all(top=bot_cell.border.top, bottom=med, left=bot_cell.border.left, right=bot_cell.border.right)
                except Exception:
                    bot_cell.border = border_all(bottom=med)

            r = end_r + 1

    # Column widths aproximados (sin tocar contenido)
    # Nombre más ancho, Hora mediana, resto compacto.
    try:
        for c in range(1, max_col + 1):
            letter = openpyxl.utils.get_column_letter(c)
            w = 16
            if col_name and c == col_name:
                w = 34
            elif col_hora and c == col_hora:
                w = 14
            elif col_ts and c == col_ts:
                w = 22
            ws.column_dimensions[letter].width = w
    except Exception:
        pass


def _clean_metric_val(val: Any) -> Any:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s in ("", " ", "-", "--", "---"):
        return None
    s_lower = s.lower()
    if s_lower in ("-/-v", "-/-a", "-a", "-v/-hz", "-v/-hz", "-/-", "-v", "-v/-", "-a/-a", "n/a", "none", "null"):
        return None
    if re.fullmatch(r"[-/\s]*(v|a|hz|w|kwh|kw|v/hz|a/a)?", s_lower):
        if "-" in s_lower or "/" in s_lower:
            return None
    return s


def _has_numeric_metrics(d: dict[str, Any]) -> bool:
    if not d:
        return False
    metric_patterns = ("voltage", "current", "power", "pv", "v_num", "a_num", "w_num", "battery", "batt", "pload", "pgrid", "pinverter")
    for k, v in d.items():
        if v in (None, "", " "):
            continue
        nk = _norm_key(str(k))
        if any(p in nk for p in metric_patterns):
            return True
    return False


def _get_val_from_dict(rowd: dict[str, Any], h: str, excel_to_db: dict[str, str] | None = None) -> Any:
    if not rowd or not h:
        return None
    hn = _norm_key(h)
    db_col = excel_to_db.get(hn) if excel_to_db else None

    # 1. Coincidencia directa con db_col
    if db_col and db_col in rowd and rowd.get(db_col) not in (None, "", " "):
        return rowd.get(db_col)

    # 2. Coincidencia directa con h o hn
    if h in rowd and rowd.get(h) not in (None, "", " "):
        return rowd.get(h)
    if hn in rowd and rowd.get(hn) not in (None, "", " "):
        return rowd.get(hn)

    # 3. Búsqueda difusa por norm_key y remoción de unidades (v, a, w, kwh, kw, hz)
    clean_unit = lambda s: re.sub(r"\b(v|a|w|kwh|kw|hz|num)\b", "", s).strip()
    hn_clean = clean_unit(hn)

    for k, v in rowd.items():
        if v in (None, "", " "):
            continue
        nk = _norm_key(str(k))
        if nk == hn or (db_col and nk == _norm_key(db_col)):
            return v
        nk_clean = clean_unit(nk)
        if hn_clean and nk_clean == hn_clean:
            return v
    return None


def _update_report_shinemonitor_sheet(*, ws, conn_sm: sqlite3.Connection | None, slot: str) -> None:
    """Genera/actualiza la hoja Shine Monitor desde la BD.

    Objetivo: que el Excel refleje TODOS los monitores presentes en la SQLite (aunque cambien),
    con 4 filas por monitor (Media Noche/Mañana/Medio Dia/Tarde) y las columnas solicitadas.

    Cuando se exporta un slot, solo se actualiza la fila de ese slot; las otras 3 filas se preservan.
    Si el último registro no tiene datos (status='NO_DATA'), se escribe 'NO_DATA' en Timestamp.
    """

    slot = _canonical_slot(slot)
    slot_label = _slot_label_excel(slot)
    if not slot or not slot_label:
        return

    # Columnas requeridas (en el orden pedido - device_name eliminado por redundancia)
    headers = [
        "plant_name",
        "Hora",
        "Timestamp",
        "Battery Voltage",
        "PV Voltage(V)",
        "Inverter Voltage(V)",
        "Batt Current(A)",
        "Charger Current(A)",
        "Charger Power(W)",
        "PLoad(W)",
        "PGrid(W)",
        "work state",
        "rated power(W)",
        "Grid Voltage(V)",
        "PInverter(W)",
        "Accumulated Sell Power(kWh)",
        "Accumulated Load Power(kWh)",
        "Accumulated Self_Use Power(kWh)",
        "charger work enable",
        "Accumulated PV Power(kWh)",
    ]

    # Excel header -> DB column
    excel_to_db = {
        _norm_key("Timestamp"): "Timestamp",
        _norm_key("Battery Voltage"): "Battery Voltage(V)",
        _norm_key("PV Voltage(V)"): "PV Voltage(V)",
        _norm_key("Inverter Voltage(V)"): "Inverter Voltage(V)",
        _norm_key("Batt Current(A)"): "Batt Current(A)",
        _norm_key("Charger Current(A)"): "Charger Current(A)",
        _norm_key("Charger Power(W)"): "Charger Power(W)",
        _norm_key("PLoad(W)"): "PLoad(W)",
        _norm_key("PGrid(W)"): "PGrid(W)",
        _norm_key("work state"): "work state",
        _norm_key("rated power(W)"): "rated power(W)",
        _norm_key("Grid Voltage(V)"): "Grid Voltage(V)",
        _norm_key("PInverter(W)"): "PInverter(W)",
        _norm_key("Accumulated Sell Power(kWh)"): "Accumulated Sell Power(kWh)",
        _norm_key("Accumulated Load Power(kWh)"): "Accumulated Load Power(kWh)",
        _norm_key("Accumulated Self_Use Power(kWh)"): "Accumulated Self_Use Power(kWh)",
        _norm_key("charger work enable"): "charger work enable",
        _norm_key("Accumulated PV Power(kWh)"): "Accumulated PV Power(kWh)",
    }

    hour_labels = ["Media Noche", "Mañana", "Medio Dia", "Tarde"]

    def _iter_existing_rows() -> dict[tuple[str, str], dict[str, Any]]:
        """Lee datos existentes para preservarlos: (plant, slot) -> {header_norm: value}."""
        out: dict[tuple[str, str], dict[str, Any]] = {}
        try:
            # validar header actual
            current = []
            for c in range(1, len(headers) + 1):
                v = ws.cell(1, c).value
                current.append(str(v).strip() if v is not None else "")
            if [_norm_key(x) for x in current] != [_norm_key(x) for x in headers]:
                return {}

            last_plant = ""
            for r in range(2, ws.max_row + 1):
                pv = ws.cell(r, 1).value
                hv = ws.cell(r, 2).value
                if isinstance(pv, str) and pv.strip():
                    last_plant = pv.strip()
                if not isinstance(hv, str) or not hv.strip():
                    continue
                s = _canonical_slot(hv)
                if not s:
                    continue
                key = (_norm_key(last_plant), s)
                rowd: dict[str, Any] = {}
                for c in range(1, len(headers) + 1):
                    hn = _norm_key(headers[c - 1])
                    rowd[hn] = ws.cell(r, c).value
                out[key] = rowd
        except Exception:
            return {}
        return out

    existing = _iter_existing_rows()

    # Cargar mapa de plantas desde storage/shinemonitor-plants.json
    json_pid_to_plant: dict[str, str] = {}
    try:
        sm_json_path = STORAGE_DIR / "shinemonitor-plants.json"
        if sm_json_path.exists():
            sm_data = json.loads(sm_json_path.read_text(encoding="utf-8", errors="ignore") or "{}")
            for p in (sm_data.get("plants") or []):
                p_id = str((p or {}).get("plant_id") or "").strip()
                p_nm = str((p or {}).get("name") or "").strip()
                if p_id and p_nm:
                    json_pid_to_plant[p_id] = p_nm
    except Exception:
        json_pid_to_plant = {}

    # DB: plant_id -> plant_name
    pid_to_plant: dict[str, str] = dict(json_pid_to_plant)
    try:
        for pid, pname in conn_sm.execute("SELECT plant_id, plant_name FROM meta_plants").fetchall():
            if pid is not None and pname is not None and str(pname).strip():
                pid_to_plant[str(pid)] = str(pname).strip()
    except Exception:
        pass
    try:
        from providers.supabase_client import get_supabase
        sb = get_supabase()
        if sb.is_enabled():
            res = sb.client.table("monitors_plants").select("plant_id, name").eq("provider", "shinemonitor").execute()
            if res and hasattr(res, "data") and res.data:
                for r in res.data:
                    p_id = str(r.get("plant_id") or "").strip()
                    p_nm = str(r.get("name") or "").strip()
                    if p_id and p_nm and p_nm.lower() not in ("shine monitor", "shinemonitor"):
                        pid_to_plant[p_id] = p_nm
    except Exception:
        pass

    # DB: meta_devices (principal)
    devices: dict[str, dict[str, Any]] = {}
    try:
        try:
            rows = conn_sm.execute("SELECT plant_id, device_name, table_name, device_key FROM meta_devices").fetchall()
        except Exception:
            rows = conn_sm.execute("SELECT plant_id, device_name, table_name FROM meta_devices").fetchall()
        for r in rows:
            if not r or r[1] is None or r[2] is None:
                continue
            pid = str(r[0]) if r[0] is not None else ""
            plant = pid_to_plant.get(pid, "")
            device = str(r[1]).strip()
            table = str(r[2]).strip()
            dev_k = str(r[3]).strip() if len(r) > 3 and r[3] else ""
            if not device or not table:
                continue
            k = _norm_key(plant or device)
            d = devices.setdefault(k, {"plant": plant or device, "plant_id": pid, "device": device, "device_key": dev_k, "tables": []})
            if dev_k and not d.get("device_key"):
                d["device_key"] = dev_k
            if table not in d["tables"]:
                d["tables"].append(table)
    except Exception:
        devices = {}

    # Fallback: tablas reales en sqlite_master que no estén en meta_devices.
    def _table_has_timestamp(table: str) -> bool:
        try:
            cols = [r[1] for r in conn_sm.execute(f"PRAGMA table_info('{table}')").fetchall()]
            return "Timestamp" in cols
        except Exception:
            return False

    try:
        data_tables = [
            t
            for t in _sqlite_tables(conn_sm)
            if not t.startswith("meta_") and not t.startswith("sqlite_") and _table_has_timestamp(t)
        ]
    except Exception:
        data_tables = []
    known_tables = set()
    for d in devices.values():
        for t in (d.get("tables") or []):
            known_tables.add(str(t))

    def _derive_device_name(table_name: str) -> str:
        s = str(table_name or "").strip().replace("_", " ")
        s = re.sub(r"\s+", " ", s).strip()
        return s

    for t in data_tables:
        if t in known_tables:
            continue
        dev = _derive_device_name(t)
        k = _norm_key(dev)
        d = devices.setdefault(k, {"plant": dev, "device": dev, "tables": []})
        if t not in d["tables"]:
            d["tables"].append(t)

    device_list = list(devices.values())
    device_list.sort(key=lambda x: _norm_key(x.get("plant") or ""))

    # Combinar o complementar desde Supabase para asegurar que todos los monitores remotos aparezcan
    existing_keys = {_norm_key(d.get("plant") or "") for d in device_list}
    sm_tel_preview = _fetch_supabase_telemetry_map("shinemonitor")
    for dev_k, m in sm_tel_preview.items():
        if "test" in dev_k:
            continue
        pname = str(m.get("plant_name") or m.get("plant") or "").strip()
        dname = str(m.get("device_name") or m.get("device") or dev_k).strip()
        pid = str(m.get("plant_id") or "").strip()
        if not pname and pid:
            pname = pid_to_plant.get(pid, "")
        target_name = pname or dname
        k = _norm_key(target_name)
        if k not in existing_keys:
            existing_keys.add(k)
            device_list.append({
                "plant": target_name,
                "plant_id": pid,
                "device": dname,
                "device_key": dev_k,
                "tables": [],
            })
    device_list.sort(key=lambda x: _norm_key(x.get("plant") or ""))

    # Limpiar hoja (valores + merges) para reconstruir la grilla ordenada
    try:
        for rng in list(getattr(ws, "merged_cells", []).ranges):
            try:
                ws.unmerge_cells(str(rng))
            except Exception:
                pass
    except Exception:
        pass
    try:
        if ws.max_row:
            ws.delete_rows(1, ws.max_row)
    except Exception:
        for r in range(1, ws.max_row + 1):
            for c in range(1, ws.max_column + 1):
                try:
                    ws.cell(r, c).value = None
                except Exception:
                    pass

    # Escribir header
    for c, h in enumerate(headers, start=1):
        cell = ws.cell(1, c)
        cell.value = h
        try:
            cell.font = openpyxl.styles.Font(bold=True)
        except Exception:
            pass
    ws.freeze_panes = "A2"

    sm_telemetry = sm_tel_preview

    def _latest_any_row(tables: list[str], dev_key: str = "", dev_name: str = "", plant_name: str = "", plant_id: str = "") -> dict[str, Any] | None:
        raw_key = dev_key.split("__")[0].strip() if "__" in dev_key else dev_key
        clean_name = _extract_name_from_key(dev_key)
        cands = [plant_name, clean_name, dev_key, raw_key, dev_name, plant_id] + tables
        for c in cands:
            if c:
                nk = _norm_key(str(c))
                if nk and nk in sm_telemetry:
                    return sm_telemetry[nk]

        best = None
        best_id = -1
        if conn_sm:
            for t in tables:
                rd = _sqlite_latest_row(conn_sm, t)
                if not rd:
                    continue
                try:
                    rid = int(rd.get("id") or 0)
                except Exception:
                    rid = 0
                if rid > best_id:
                    best_id = rid
                    best = rd
        return best

    def _clean_display_name(val: str) -> str:
        if not val:
            return ""
        s = str(val).strip()
        s = re.sub(r"\s+anchor$", "", s, flags=re.I)
        s = re.sub(r"^dev\s+", "", s, flags=re.I)
        m = re.search(r"([a-zA-Z0-9_-]{6,25})", s)
        if m and (" " in s or len(s) > 20):
            s = m.group(1)
        return s.strip()

    def _extract_name_from_key(text: str) -> str:
        if not text:
            return ""
        s = str(text).strip()
        if "__" in s:
            name_part = s.split("__")[-1].strip()
            if name_part and not _is_invalid_plant_name(name_part):
                return name_part
        return ""

    def _is_invalid_plant_name(pname: str) -> bool:
        if not pname or not str(pname).strip():
            return True
        s = str(pname).strip().lower()
        invalid_exact = {"shine monitor", "shinemonitor", "growatt", "growhatt", "values", "provider", "n/a", "none", "null", "unknown", "sin datos", "sin nombre", "inversor (sin nombre)", "999999", "planta 999999", "test"}
        if s in invalid_exact:
            return True
        if (
            s.startswith("dev ")
            or s.startswith("device_")
            or s.startswith("device ")
            or s.startswith("inversor dev")
            or s.startswith("inversor (sin nombre)")
            or "sin nombre" in s
            or s.endswith("anchor")
            or "b0021" in s
            or "5 512" in s
        ):
            return True
        return False

    def _resolve_plant_name(d: dict[str, Any], best: dict[str, Any] | None) -> str:
        # 0. Extraer sufijo __ (formato DEV$#...__NombrePlanta)
        for cand_key in (d.get("device_key"), d.get("device"), d.get("plant"), (best or {}).get("device_key"), (best or {}).get("plant_name")):
            extracted = _extract_name_from_key(str(cand_key or ""))
            if extracted:
                return extracted

        # 1. Nombre directo de la planta si es válido
        p = str(d.get("plant") or "").strip()
        if not _is_invalid_plant_name(p):
            return p

        # 2. Búsqueda por plant_id directo
        pid = str(d.get("plant_id") or "").strip()
        if pid and pid in pid_to_plant:
            return pid_to_plant[pid]

        # 3. Búsqueda en el último registro disponible (best)
        if best:
            cand = str(best.get("plant_name") or best.get("plant") or "").strip()
            if not _is_invalid_plant_name(cand):
                return cand
            cand_pid = str(best.get("plant_id") or "").strip()
            if cand_pid and cand_pid in pid_to_plant:
                return pid_to_plant[cand_pid]

        # 4. Extraer ID numérico (5-8 dígitos) de device_key, tablas o device_name
        search_txt = f"{d.get('device_key') or ''} {' '.join(d.get('tables') or [])} {d.get('device') or ''} {p}"
        m = re.search(r"(\d{5,8})", search_txt)
        if m:
            extracted_pid = m.group(1)
            if extracted_pid in pid_to_plant:
                return pid_to_plant[extracted_pid]

        # 5. Nombre del dispositivo si es válido
        dev = str(d.get("device") or "").strip()
        if not _is_invalid_plant_name(dev):
            return _clean_display_name(dev)

        # 6. Nombre derivado de la tabla
        tables = list(d.get("tables") or [])
        if tables:
            derived = _derive_device_name(tables[0])
            if not _is_invalid_plant_name(derived):
                return derived

        # 7. Fallback amigable
        if pid:
            return f"Planta {pid}"
        dev_k = str(d.get("device_key") or "").strip()
        if dev_k:
            extracted = _extract_name_from_key(dev_k)
            if extracted:
                return extracted
            m_ser = re.search(r"B\d{10,15}", dev_k)
            if m_ser:
                return f"Inversor {m_ser.group(0)}"
        return "Inversor (Sin Nombre)"

    sm_slot_telemetry = _fetch_supabase_telemetry_by_slot_map("shinemonitor")

    # Construir filas
    row = 2
    for d in device_list:
        device = str(d.get("device") or "").strip()
        tables = list(d.get("tables") or [])
        best = _latest_any_row(tables, d.get("device_key") or "", device)
        if best and not _is_db_row_from_today(best) and not _is_today(best.get("timestamp")) and not _is_today(best.get("update_time")):
            best = None
        plant = _resolve_plant_name(d, best)
        if _is_invalid_plant_name(plant) and best is None:
            continue

        # Preservar datos existentes para los 4 slots
        for i, hl in enumerate(hour_labels):
            r = row + i
            if i == 0:
                ws.cell(r, 1).value = plant
            ws.cell(r, 2).value = hl

            slot_i = _canonical_slot(hl)
            is_after = False
            try:
                slots_order = ["medianoche", "manana", "mediodia", "tarde"]
                if slots_order.index(slot_i) > slots_order.index(slot):
                    is_after = True
            except ValueError:
                pass
            k_cands = [(_norm_key(plant), slot_i), (_norm_key(d.get("device_key") or ""), slot_i), (_norm_key(d.get("device") or ""), slot_i)]
            prev = {}
            if not is_after:
                for kc in k_cands:
                    if kc[0] and kc in existing:
                        prev = existing[kc]
                        break
            # Fallback a Supabase por slot si el Excel no tenía la data previa o métricas numéricas completas
            if (not prev or not _has_numeric_metrics(prev)) and not is_after:
                for ck in (d.get("device_key"), plant, d.get("device"), d.get("plant_id")):
                    if ck:
                        supa_m = sm_slot_telemetry.get((_norm_key(ck), slot_i))
                        if supa_m:
                            prev = supa_m
                            break
            # Saneamiento anti-duplicación: si prev contiene un timestamp que no pertenece a este slot_i, descartarlo
            if prev:
                prev_ts = prev.get("timestamp") or prev.get("update_time") or prev.get("Timestamp")
                if prev_ts and _is_today(prev_ts):
                    prev_slot = _slot_for_timestamp(prev_ts)
                    if prev_slot and prev_slot != slot_i:
                        prev = {}
            has_prev_val = any(v not in (None, "", " ") for k_v, v in prev.items() if _norm_key(k_v) not in (_norm_key("plant_name"), _norm_key("hora"))) if prev else False
            for c, h in enumerate(headers, start=1):
                hn = _norm_key(h)
                if hn in (_norm_key("plant_name"), _norm_key("hora")):
                    continue
                p_val = _get_val_from_dict(prev, h, excel_to_db) if prev else None
                if hn == _norm_key("timestamp"):
                    if p_val in (None, "", " "):
                        p_val = "SIN DATOS" if (not is_after and not has_prev_val) else None
                    else:
                        p_val = _format_short_timestamp(p_val)
                elif p_val in (None, "", " "):
                    p_val = None
                else:
                    p_val = _clean_metric_val(p_val)
                ws.cell(r, c).value = p_val

            if prev:
                _apply_row_fill_if_offgrid(ws, r, len(headers), prev.get("status") or prev.get("timestamp") or "")

        # Merge plant over 4 rows
        try:
            ws.merge_cells(start_row=row, start_column=1, end_row=row + 3, end_column=1)
        except Exception:
            pass

        # Actualizar solo el slot pedido con la fila correspondiente a este horario
        best = _latest_any_row(tables, d.get("device_key") or "", device, plant, d.get("plant_id") or "")
        if best and not _is_today(best.get("timestamp")) and not _is_today(best.get("update_time")) and not _is_today(best.get("inserted_at")) and not _is_db_row_from_today(best):
            best = None

        # Saneamiento anti-duplicación: verificar que best pertenezca estrictamente al slot pedido (ej. no repetir datos de mañana en la tarde)
        if best:
            best_ts = best.get("timestamp") or best.get("update_time") or best.get("Timestamp") or best.get("inserted_at")
            best_slot = _slot_for_timestamp(best_ts)
            if best_slot and best_slot != slot:
                # La lectura no pertenece a este turno; buscar si hay registro específico para este turno en Supabase
                specific_slot_data = None
                for ck in (d.get("device_key"), plant, d.get("device"), d.get("plant_id")):
                    if ck:
                        supa_m = sm_slot_telemetry.get((_norm_key(ck), slot))
                        if supa_m:
                            specific_slot_data = supa_m
                            break
                best = specific_slot_data

        # buscar fila del slot en este bloque
        for i, hl in enumerate(hour_labels):
            if _canonical_slot(hl) != slot:
                continue
            r = row + i
            if best is None:
                for c, h in enumerate(headers, start=1):
                    hn = _norm_key(h)
                    if hn in (_norm_key("plant_name"), _norm_key("hora")):
                        continue
                    if hn == _norm_key("timestamp"):
                        ws.cell(r, c).value = "SIN DATOS"
                    else:
                        ws.cell(r, c).value = None
            else:
                status = str(best.get("status") or "").strip()
                for c, h in enumerate(headers, start=1):
                    hn = _norm_key(h)
                    if hn in (_norm_key("plant_name"), _norm_key("hora")):
                        continue
                    db_col = excel_to_db.get(hn)
                    val = None
                    if db_col and db_col in best:
                        val = best.get(db_col)
                    elif h in best:
                        val = best.get(h)
                    elif hn in best:
                        val = best.get(hn)
                    else:
                        for bk, bv in best.items():
                            if _norm_key(bk) == hn or (db_col and _norm_key(bk) == _norm_key(db_col)):
                                val = bv
                                break

                    if hn == _norm_key("timestamp"):
                        if val in (None, "", " "):
                            val = status or "SIN DATOS"
                        else:
                            val = _format_short_timestamp(val)
                    elif val in (None, "", " "):
                        val = None
                    else:
                        val = _clean_metric_val(val)
                    ws.cell(r, c).value = val
                _apply_row_fill_if_offgrid(ws, r, len(headers), status)
            break

        row += 4

        # Fila separadora (espacio visual entre bloques)
        sep_r = row
        ws.cell(sep_r, 1)  # crea la fila aunque quede vacía
        try:
            ws.row_dimensions[sep_r].height = 8
        except Exception:
            pass
        row += 1


def _update_report_values_sheet(*, ws, conn_values: sqlite3.Connection | None, slot: str) -> None:
    """Genera/actualiza la hoja Values desde la BD o Supabase."""
    slot = _canonical_slot(slot)
    slot_label = _slot_label_excel(slot)
    if not slot or not slot_label:
        return

    hour_labels = ["Media Noche", "Mañana", "Medio Dia", "Tarde"]

    # Tablas de medición típicas en Values: m_*
    def _values_measurement_tables() -> list[str]:
        try:
            tabs = [t for t in _sqlite_tables(conn_values) if t.startswith("m_")] if conn_values else []
        except Exception:
            tabs = []
        return tabs

    # meta_monitors: monitor_name -> table_name
    monitors: list[tuple[str, str]] = []
    try:
        rows = conn_values.execute("SELECT monitor_name, table_name FROM meta_monitors").fetchall()
        for r in rows:
            if not r or r[0] is None or r[1] is None:
                continue
            name = str(r[0]).strip()
            t = str(r[1]).strip()
            if name and t:
                monitors.append((name, t))
    except Exception:
        monitors = []

    known_tables = {t for _, t in monitors}

    def _derive_monitor_name(table_name: str) -> str:
        # m_SFApure_Inv1_B2V600_xxx -> SFApure Inv1 B2V600 xxx
        s = str(table_name or "").strip()
        if s.startswith("m_"):
            s = s[2:]
        s = s.replace("_", " ")
        s = re.sub(r"\s+", " ", s).strip()
        return s

    for t in _values_measurement_tables():
        if t in known_tables:
            continue
        monitors.append((_derive_monitor_name(t), t))

    values_telemetry = _fetch_supabase_telemetry_map("values")
    values_slot_telemetry = _fetch_supabase_telemetry_by_slot_map("values")
    if not monitors:
        for dev_k, m in values_telemetry.items():
            if dev_k in ("test_rest_fallback", "test_key_225"):
                continue
            mname = str(m.get("monitor_name") or m.get("name") or dev_k)
            monitors.append((mname, dev_k))

    # Orden estable
    monitors.sort(key=lambda x: (_norm_key(x[0]), _norm_key(x[1])))

    # meta_columns: (table_name, column_name) -> header_text
    coltext_by_table_col: dict[tuple[str, str], str] = {}
    try:
        rows = conn_values.execute("SELECT table_name, header_text, column_name FROM meta_columns").fetchall()
        for r in rows:
            if not r or r[0] is None or r[1] is None or r[2] is None:
                continue
            coltext_by_table_col[(str(r[0]), str(r[2]))] = str(r[1])
    except Exception:
        coltext_by_table_col = {}

    def _table_columns_after_first3(table_name: str) -> list[str]:
        try:
            cols = [r[1] for r in conn_values.execute(f"PRAGMA table_info('{table_name}')").fetchall()]
            return [c for c in (cols[3:] if len(cols) > 3 else []) if c]
        except Exception:
            return []

    # Definir headers dinámicos (unión) usando el orden de columnas en la tabla
    metric_headers: list[str] = []
    seen: set[str] = set()
    for _, t in monitors:
        for col in _table_columns_after_first3(t):
            ht = coltext_by_table_col.get((t, col)) or col
            # normalizar "Marca de Tiempo" a "Timestamp"
            if _norm_key(str(ht)) in ("marca de tiempo", "marca tiempo", "timestamp", "time"):
                ht = "Timestamp"
            ht = str(ht).strip()
            if not ht:
                continue
            nk = _norm_key(ht)
            if nk in seen:
                continue
            seen.add(nk)
            metric_headers.append(ht)

    # Forzar Timestamp al inicio si existe, conservando el orden original.
    # No usar list.index dentro de sort: CPython vacía la lista temporalmente durante sort.
    pos = {_norm_key(h): i for i, h in enumerate(metric_headers)}
    metric_headers.sort(key=lambda h: (0 if _norm_key(h) == _norm_key("Timestamp") else 1, pos.get(_norm_key(h), 10**9)))

    if not metric_headers:
        headers = ["Nodo", "Hora", "timestamp", "battery_voltage", "pv1_voltage", "pv2_voltage", "inverter_voltage", "bms_battery_voltage", "load_current", "batt_current", "pv1_charger_current", "bms_battery_current", "pv2_charger_current", "pv1_charger_power", "pv2_charger_power", "pv_total_charger_power", "soc", "pload", "pgrid", "work_state", "grid_voltage", "software_version", "rated_power", "inverter_current", "grid_current", "pinverter", "sinverter", "sgrid", "sload", "qinverter", "qgrid", "qload", "inverter_frequency", "grid_frequency", "ac_radiator_temp", "transformer_temp", "dc_radiator_temp", "accum_charger_power", "accum_discharger_power", "accum_buy_power", "accum_sell_power", "accum_load_power", "accum_self_use_power", "batt_power", "charger_work_enable", "pv_cumulative_power", "bms_battery_temp", "estado_bateria", "estado_soc"]
    else:
        headers = ["monitor_name", "Hora"] + metric_headers

    # Leer datos existentes para preservarlos (monitor, slot) -> {header_norm: value}
    def _read_existing() -> dict[tuple[str, str], dict[str, Any]]:
        out: dict[tuple[str, str], dict[str, Any]] = {}
        try:
            current = []
            for c in range(1, len(headers) + 1):
                v = ws.cell(1, c).value
                current.append(str(v).strip() if v is not None else "")
            if [_norm_key(x) for x in current] != [_norm_key(x) for x in headers]:
                return {}

            last_mon = ""
            for r in range(2, ws.max_row + 1):
                mv = ws.cell(r, 1).value
                hv = ws.cell(r, 2).value
                if isinstance(mv, str) and mv.strip():
                    last_mon = mv.strip()
                if not isinstance(hv, str) or not hv.strip() or not last_mon:
                    continue
                s = _canonical_slot(hv)
                if not s:
                    continue
                key = (_norm_key(last_mon), s)
                rowd: dict[str, Any] = {}
                for c in range(1, len(headers) + 1):
                    hn = _norm_key(headers[c - 1])
                    rowd[hn] = ws.cell(r, c).value
                out[key] = rowd
        except Exception:
            return {}
        return out

    existing = _read_existing()

    # Limpiar hoja y reconstruir
    try:
        for rng in list(getattr(ws, "merged_cells", []).ranges):
            try:
                ws.unmerge_cells(str(rng))
            except Exception:
                pass
    except Exception:
        pass
    try:
        if ws.max_row:
            ws.delete_rows(1, ws.max_row)
    except Exception:
        pass

    for c, h in enumerate(headers, start=1):
        cell = ws.cell(1, c)
        cell.value = h
        try:
            cell.font = openpyxl.styles.Font(bold=True)
        except Exception:
            pass
    ws.freeze_panes = "A2"

    # Preconstruir mapeo: table -> {header_norm -> column_name}
    table_map: dict[str, dict[str, str]] = {}
    for _, t in monitors:
        m: dict[str, str] = {}
        for col in _table_columns_after_first3(t):
            ht = coltext_by_table_col.get((t, col)) or col
            if _norm_key(str(ht)) in ("marca de tiempo", "marca tiempo", "timestamp", "time"):
                ht = "Timestamp"
            m[_norm_key(str(ht))] = col
        table_map[t] = m

    def _latest_row(table: str) -> dict[str, Any] | None:
        return _sqlite_latest_row(conn_values, table)

    def _sqlite_values_by_slot(table: str) -> dict[str, dict[str, Any]]:
        out_slots: dict[str, dict[str, Any]] = {}
        if conn_values is None:
            return out_slots
        try:
            cols = _sqlite_columns(conn_values, table)
            if not cols:
                return out_slots
            rows = conn_values.execute(
                f'SELECT * FROM "{table}" ORDER BY id DESC LIMIT 12'
            ).fetchall()
            for rw in rows:
                d = dict(zip(cols, rw))
                rt = str(d.get("row_timestamp") or "").strip()
                ca = str(d.get("captured_at") or "").strip()
                if not _is_today(rt) and not _is_today(ca):
                    continue
                for cand in (rt, ca):
                    if cand and _is_today(cand):
                        cs = _slot_for_timestamp(cand)
                        if cs and cs not in out_slots:
                            out_slots[cs] = d
        except Exception:
            pass
        return out_slots

    row = 2
    for mon_name, t in monitors:
        if not mon_name or not t:
            continue
        colmap = table_map.get(t, {})
        sqlite_by_slot = _sqlite_values_by_slot(t)

        # Escribir bloque de 4 filas
        for i, hl in enumerate(hour_labels):
            r = row + i
            if i == 0:
                ws.cell(r, 1).value = mon_name
            ws.cell(r, 2).value = hl

            slot_i = _canonical_slot(hl)
            is_after = False
            try:
                slots_order = ["medianoche", "manana", "mediodia", "tarde"]
                if slots_order.index(slot_i) > slots_order.index(slot):
                    is_after = True
            except ValueError:
                pass
            k_cands = [(_norm_key(mon_name), slot_i), (_norm_key(t), slot_i)]
            prev = {}
            if not is_after:
                for kc in k_cands:
                    if kc[0] and kc in existing:
                        prev = existing[kc]
                        break
            if (not prev or not _has_numeric_metrics(prev)) and not is_after:
                for ck in (t, mon_name):
                    if ck:
                        supa_m = values_slot_telemetry.get((_norm_key(ck), slot_i))
                        if supa_m:
                            prev = supa_m
                            break
            if (not prev or not _has_numeric_metrics(prev)) and not is_after:
                local_slot = sqlite_by_slot.get(slot_i)
                if local_slot:
                    prev = local_slot
            # Saneamiento anti-duplicación: si prev contiene un timestamp que no pertenece a este slot_i, descartarlo
            if prev:
                prev_ts = prev.get("timestamp") or prev.get("update_time") or prev.get("row_timestamp") or prev.get("Timestamp") or prev.get("captured_at")
                if prev_ts and _is_today(prev_ts):
                    prev_slot = _slot_for_timestamp(prev_ts)
                    if prev_slot and prev_slot != slot_i:
                        prev = {}
            has_prev_val = any(v not in (None, "", " ") for k_v, v in prev.items() if _norm_key(k_v) not in (_norm_key("monitor_name"), _norm_key("hora"))) if prev else False
            for c, h in enumerate(headers, start=1):
                hn = _norm_key(h)
                if hn in (_norm_key("monitor_name"), _norm_key("hora")):
                    continue
                db_col = colmap.get(hn)
                p_val = prev.get(db_col) if (prev and db_col and db_col in prev) else (_get_val_from_dict(prev, h) if prev else None)
                if hn == _norm_key("timestamp"):
                    if p_val in (None, "", " "):
                        p_val = prev.get("row_timestamp") or prev.get("captured_at") if prev else None
                    if p_val in (None, "", " "):
                        p_val = "SIN DATOS" if (not is_after and not has_prev_val) else None
                    else:
                        p_val = _format_short_timestamp(p_val)
                elif p_val in (None, "", " "):
                    p_val = None
                else:
                    p_val = _clean_metric_val(p_val)
                ws.cell(r, c).value = p_val

            if prev:
                _apply_row_fill_if_offgrid(ws, r, len(headers), prev.get("status") or prev.get("timestamp") or "")

        try:
            ws.merge_cells(start_row=row, start_column=1, end_row=row + 3, end_column=1)
        except Exception:
            pass

        # Actualizar solo el slot pedido — priorizar Supabase sobre SQLite local
        best = values_telemetry.get(_norm_key(t)) or values_telemetry.get(_norm_key(mon_name))
        if best is None:
            db_row = _latest_row(t)
            if db_row is not None and not _is_db_row_from_today(db_row):
                db_row = None
            best = db_row

        # Saneamiento anti-duplicación: verificar que best pertenezca estrictamente al slot pedido
        if best:
            best_ts = (
                best.get("timestamp")
                or best.get("update_time")
                or best.get("row_timestamp")
                or best.get("Timestamp")
                or best.get("inserted_at")
                or best.get("captured_at")
            )
            best_slot = _slot_for_timestamp(best_ts)
            if best_slot and best_slot != slot:
                specific = None
                for ck in (t, mon_name):
                    if ck:
                        supa_m = values_slot_telemetry.get((_norm_key(ck), slot))
                        if supa_m:
                            specific = supa_m
                            break
                if specific is None:
                    specific = sqlite_by_slot.get(slot)
                best = specific

        # buscar fila del slot
        target_r = None
        for i, hl in enumerate(hour_labels):
            if _canonical_slot(hl) == slot:
                target_r = row + i
                break
        if target_r is not None:
            if best is None:
                for c, h in enumerate(headers, start=1):
                    hn = _norm_key(h)
                    if hn in (_norm_key("monitor_name"), _norm_key("nodo"), _norm_key("hora")):
                        continue
                    if hn == _norm_key("timestamp"):
                        ws.cell(target_r, c).value = "SIN DATOS"
                    else:
                        ws.cell(target_r, c).value = None
            else:
                status = str(best.get("status") or "").strip()
                for c, h in enumerate(headers, start=1):
                    hn = _norm_key(h)
                    if hn in (_norm_key("monitor_name"), _norm_key("nodo"), _norm_key("hora")):
                        continue
                    db_col = colmap.get(hn)
                    val = None
                    if db_col and db_col in best:
                        val = best.get(db_col)
                    elif h in best:
                        val = best.get(h)
                    elif hn in best:
                        val = best.get(hn)
                    else:
                        for bk, bv in best.items():
                            if _norm_key(bk) == hn:
                                val = bv
                                break
                    if hn == _norm_key("timestamp"):
                        if val in (None, "", " "):
                            val = best.get("row_timestamp") or best.get("captured_at")
                        if val in (None, "", " "):
                            val = status or "SIN DATOS"
                        else:
                            val = _format_short_timestamp(val)
                    elif val in (None, "", " "):
                        val = None
                    else:
                        val = _clean_metric_val(val)
                    ws.cell(target_r, c).value = val
                _apply_row_fill_if_offgrid(ws, target_r, len(headers), status)

        row += 4

        # Fila separadora (espacio visual entre bloques)
        sep_r = row
        ws.cell(sep_r, 1)
        try:
            ws.row_dimensions[sep_r].height = 8
        except Exception:
            pass
        row += 1


def _match_growatt_plant_to_table(plant_name: str, tables: list[str]) -> str | None:
    norm_p = _norm_key(plant_name)
    best_t = None
    best_score = 0
    stop_words = {"nodo", "respaldo", "1er", "2do", "respald"}
    keywords = [w for w in norm_p.split() if len(w) >= 3 and w not in stop_words]
    serial_kws = [w for w in keywords if len(w) >= 7 and any(c.isdigit() for c in w)]
    plant_kws = [w for w in keywords if w not in serial_kws]
    for t in tables:
        norm_t = _norm_key(t.replace("g_", "").replace("_", " "))
        # Exigir que al menos una palabra clave del nombre de la planta coincida
        # (evita que seriales repetidos entre plantas distintas como HUEFBJV03H o HUEFBJV006 se crucen)
        if plant_kws and not any(pk in norm_t for pk in plant_kws):
            continue
        score = 0
        for kw in keywords:
            if kw in norm_t:
                if kw in serial_kws:
                    score += 50
                else:
                    score += len(kw)
        if score > best_score:
            best_score = score
            best_t = t
    return best_t if best_score > 0 else None


def _update_report_growatt_sheet(*, ws, conn_growatt: sqlite3.Connection | None, slot: str) -> None:
    """Genera/actualiza la hoja Growhatt desde la BD de Growatt, cache local o Supabase."""

    slot = _canonical_slot(slot)
    slot_label = _slot_label_excel(slot)
    if not slot or not slot_label:
        return

    slot_order = ["medianoche", "manana", "mediodia", "tarde"]
    target_idx = slot_order.index(slot) if slot in slot_order else 1

    headers = [
        "Nodo", "Hora", "Update Time", "Connection Status", "Battery Voltage",
        "PV1/PV2 Voltage", "PV1/PV2 Recharging Current", "Total Charge Current",
        "AC Input Voltage/Frequency", "AC output Voltage Frequency"
    ]

    standard_inverters = [
        {"name": "Nodo 1er Respaldo Ultimas Noticias HUEFBJV03H", "plant": "Nodo 1er Respaldo Ultimas Noticias", "serial": "HUEFBJV03H"},
        {"name": "Nodo 1er Respaldo Ultimas Noticias HUEFBJV05N", "plant": "Nodo 1er Respaldo Ultimas Noticias", "serial": "HUEFBJV05N"},
        {"name": "Nodo Monte Cristo I TSE7A45046", "plant": "Nodo Monte Cristo I", "serial": "TSE7A45046"},
        {"name": "Nodo Antimano HUEFBJV021", "plant": "Nodo Antimano", "serial": "HUEFBJV021"},
        {"name": "Nodo Provemed 2do Respald TSE7A4504E", "plant": "Nodo Provemed 2do Respald", "serial": "TSE7A4504E"},
        {"name": "Nodo Porlamar 2do Respald HUEFBJV006", "plant": "Nodo Porlamar 2do Respald", "serial": "HUEFBJV006"},
        {"name": "Nodo Casanay HUEFBJV006", "plant": "Nodo Casanay", "serial": "HUEFBJV006"},
        {"name": "Nodo Casanay TSE7A4502J", "plant": "Nodo Casanay", "serial": "TSE7A4502J"},
        {"name": "Nodo CC las Vegas Petar HUEFBJV03H", "plant": "Nodo CC las Vegas / Petar", "serial": "HUEFBJV03H"},
    ]

    # Leer datos ya existentes en la hoja para preservar turnos anteriores de hoy
    existing_sheet_data: dict[tuple[str, str], dict[int, Any]] = {}
    last_known_plant = ""
    for r in range(2, ws.max_row + 1):
        c1_val = ws.cell(r, 1).value
        c2_val = ws.cell(r, 2).value
        if c1_val and str(c1_val).strip() and _norm_key(str(c1_val)) not in (_norm_key("nodo"), _norm_key("hora")):
            last_known_plant = str(c1_val).strip()
        cs = _canonical_slot(str(c2_val or ""))
        if cs and last_known_plant:
            c3_val = ws.cell(r, 3).value
            if c3_val and _is_today(c3_val):
                row_vals = {c: ws.cell(r, c).value for c in range(3, 11)}
                existing_sheet_data[(_norm_key(last_known_plant), cs)] = row_vals

    # Descombinar todas las celdas antes de reestructurar
    for rng in list(getattr(ws, "merged_cells", []).ranges):
        try:
            ws.unmerge_cells(str(rng))
        except Exception:
            pass

    # Limpiar filas y escribir headers estándar
    try:
        if ws.max_row:
            ws.delete_rows(1, ws.max_row)
    except Exception:
        pass

    for c_idx, h in enumerate(headers, start=1):
        cell = ws.cell(1, c_idx)
        cell.value = h
        try:
            cell.font = openpyxl.styles.Font(bold=True)
        except Exception:
            pass
    ws.freeze_panes = "A2"

    raw_tables = [t for t in _sqlite_tables(conn_growatt) if t.startswith("g_")] if conn_growatt else []

    # Cargar datos de caché local growatt-dashboard.json
    local_cache_results: list[dict[str, Any]] = []
    try:
        gw_cache_path = STORAGE_DIR / "growatt-dashboard.json"
        if gw_cache_path.exists():
            gw_data = json.loads(gw_cache_path.read_text(encoding="utf-8", errors="ignore") or "{}")
            local_cache_results = gw_data.get("results") or []
    except Exception:
        local_cache_results = []

    # Cargar telemetría remota de Supabase
    growatt_slot_telemetry = _fetch_supabase_telemetry_by_slot_map("growatt")
    growatt_telemetry = _fetch_supabase_telemetry_map("growatt")

    curr_r = 2
    for inv in standard_inverters:
        plant_display_name = inv["name"]
        plant_base_name = inv["plant"]
        serial_code = inv["serial"]
        norm_disp = _norm_key(plant_display_name)
        norm_ser = _norm_key(serial_code)
        min_r = curr_r
        max_r = curr_r + 3

        # Formatear Columna 1 (Nodo) combinada verticalmente en las 4 filas del turno
        ws.cell(min_r, 1).value = plant_display_name
        try:
            ws.cell(min_r, 1).font = openpyxl.styles.Font(bold=True, color="12324A")
            ws.cell(min_r, 1).alignment = openpyxl.styles.Alignment(horizontal="center", vertical="center", wrap_text=True)
            ws.merge_cells(start_row=min_r, start_column=1, end_row=max_r, end_column=1)
        except Exception:
            pass

        # Identificar filas de horario
        slot_rows: dict[str, int] = {}
        for i, hl in enumerate(["Medianoche", "Mañana", "Mediodía", "Tarde"]):
            r_num = min_r + i
            ws.cell(r_num, 2).value = hl
            slot_rows[_canonical_slot(hl)] = r_num

        # 1. Buscar en SQLite (últimas filas de hoy agrupadas por turno)
        matched_t = _match_growatt_plant_to_table(plant_display_name, raw_tables)
        sqlite_row = None
        sqlite_by_slot: dict[str, dict[str, Any]] = {}
        if matched_t and conn_growatt:
            try:
                conn_growatt.row_factory = sqlite3.Row
                db_rows = conn_growatt.execute(f'SELECT * FROM "{matched_t}" ORDER BY id DESC LIMIT 12').fetchall()
                if db_rows:
                    sqlite_row = dict(db_rows[0])
                    for dbr in db_rows:
                        d_dict = dict(dbr)
                        u_ts = d_dict.get("update_time")
                        i_ts = d_dict.get("inserted_at")
                        if not _is_today(u_ts) and not _is_today(i_ts):
                            continue
                        for cand_ts in (u_ts, i_ts):
                            if cand_ts and _is_today(cand_ts):
                                cs = _slot_for_timestamp(cand_ts)
                                if cs and cs not in sqlite_by_slot:
                                    sqlite_by_slot[cs] = d_dict
            except Exception:
                sqlite_row = None

        # 2. Buscar en caché local (exigiendo coincidencia tanto de planta base como de serial)
        cache_row = None
        norm_pbase = _norm_key(plant_base_name)
        for res in local_cache_results:
            r_pname = _norm_key(str(res.get("plant_name") or ""))
            r_serial = _norm_key(str(res.get("device_serial") or ""))
            plant_matches = bool(r_pname and (r_pname in norm_pbase or norm_pbase in r_pname or r_pname in norm_disp))
            serial_matches = (not norm_ser) or (not r_serial) or (r_serial == norm_ser)
            if plant_matches and serial_matches:
                m_dict = dict(res.get("metrics") or {})
                m_row = dict(res.get("row") or {})
                panel = dict(res.get("panel_device") or {})
                cache_row = {
                    "update_time": panel.get("update_time") or m_row.get("update_time") or res.get("scraped_at"),
                    "inserted_at": res.get("scraped_at"),
                    "connection_status": panel.get("connection_status") or m_row.get("connection_status") or "Online",
                    "battery_voltage": m_row.get("battery_voltage") or m_dict.get("Battery Voltage") or m_dict.get("battery_voltage"),
                    "pv1_pv2_voltage": m_row.get("pv1_pv2_voltage") or m_dict.get("PV1/PV2 Voltage") or m_dict.get("pv1_pv2_voltage"),
                    "pv1_pv2_recharging_current": m_row.get("pv1_pv2_recharging_current") or m_dict.get("PV1/PV2 Recharging Current"),
                    "total_charge_current": m_row.get("total_charge_current") or m_dict.get("Total Charge Current"),
                    "ac_input_voltage_frequency": m_row.get("ac_input_voltage_frequency") or m_dict.get("Ac Input Voltage/Frequency") or m_dict.get("AC Input Voltage/Frequency"),
                    "ac_output_voltage_frequency": m_row.get("ac_output_voltage_frequency") or m_dict.get("AC Output Voltage/Frequency"),
                }
                break

        # 3. Buscar en Supabase (sin usar norm_ser aislado para evitar colisión entre plantas con mismo serial)
        supa_row = None
        search_keys = [
            norm_disp,
            matched_t,
            f"{plant_base_name} {serial_code}",
        ]
        for ck in search_keys:
            if ck:
                nk = _norm_key(str(ck))
                if (nk, slot) in growatt_slot_telemetry:
                    supa_row = growatt_slot_telemetry[(nk, slot)]
                    break
                elif nk in growatt_telemetry:
                    supa_row = growatt_telemetry[nk]
                    break

        # Seleccionar mejor fuente de datos para el slot
        best_data = sqlite_by_slot.get(slot)
        if not best_data:
            if sqlite_row and _has_numeric_metrics(sqlite_row):
                best_data = sqlite_row
            elif cache_row and _has_numeric_metrics(cache_row):
                best_data = cache_row
            elif supa_row and _has_numeric_metrics(supa_row):
                best_data = supa_row
            elif sqlite_row:
                best_data = sqlite_row
            elif cache_row:
                best_data = cache_row
            elif supa_row:
                best_data = supa_row

        # Saneamiento anti-duplicación: verificar que best_data pertenezca al slot pedido (por update_time o inserted_at)
        if best_data:
            u_ts = best_data.get("update_time") or best_data.get("Timestamp") or best_data.get("timestamp")
            i_ts = best_data.get("inserted_at")
            if not _is_today(u_ts) and not _is_today(i_ts):
                best_data = None
            else:
                slot_u = _slot_for_timestamp(u_ts) if _is_today(u_ts) else None
                slot_i = _slot_for_timestamp(i_ts) if _is_today(i_ts) else None
                if slot not in (slot_u, slot_i):
                    best_data = sqlite_by_slot.get(slot)
                    if not best_data and supa_row:
                        sr_u = _slot_for_timestamp(supa_row.get("update_time")) if _is_today(supa_row.get("update_time")) else None
                        sr_i = _slot_for_timestamp(supa_row.get("inserted_at")) if _is_today(supa_row.get("inserted_at")) else None
                        if slot in (sr_u, sr_i):
                            best_data = supa_row

        def _write_gw_row(row_num: int, d_row: dict[str, Any]) -> None:
            u_raw = d_row.get("update_time") or d_row.get("Timestamp") or d_row.get("timestamp")
            i_raw = d_row.get("inserted_at")
            u_time = str(u_raw if _is_today(u_raw) else (i_raw or u_raw or ""))
            conn_st = str(d_row.get("connection_status") or d_row.get("status") or "")
            b_volt = d_row.get("battery_voltage") or d_row.get("Battery Voltage")
            pv_volt = d_row.get("pv1_pv2_voltage") or d_row.get("PV1/PV2 Voltage")
            pv_curr = d_row.get("pv1_pv2_recharging_current") or d_row.get("PV1/PV2 Recharging Current")
            tot_curr = d_row.get("total_charge_current") or d_row.get("Total Charge Current")
            ac_in = d_row.get("ac_input_voltage_frequency") or d_row.get("Ac Input Voltage/Frequency") or d_row.get("AC Input Voltage/Frequency")
            ac_out = d_row.get("ac_output_voltage_frequency") or d_row.get("AC Output Voltage/Frequency")

            ws.cell(row_num, 3).value = _format_short_timestamp(u_time) if u_time else None
            ws.cell(row_num, 4).value = conn_st or None
            ws.cell(row_num, 5).value = _clean_metric_val(b_volt) if b_volt else None
            ws.cell(row_num, 6).value = _clean_metric_val(pv_volt) if pv_volt else None
            ws.cell(row_num, 7).value = _clean_metric_val(pv_curr) if pv_curr else None
            ws.cell(row_num, 8).value = _clean_metric_val(tot_curr) if tot_curr else None
            ws.cell(row_num, 9).value = _clean_metric_val(ac_in) if ac_in else None
            ws.cell(row_num, 10).value = _clean_metric_val(ac_out) if ac_out else None
            _apply_row_fill_if_offgrid(ws, row_num, len(headers), conn_st)

        # Actualizar cada franja horaria respetando las reglas de slots pasados vs futuros
        for s_name, r_idx in slot_rows.items():
            if not r_idx:
                continue
            try:
                s_idx = slot_order.index(s_name)
            except ValueError:
                s_idx = 0

            # Slots futuros: no sobreescribir ni forzar SIN DATOS
            if s_idx > target_idx:
                continue

            # Si es el slot actual solicitado
            if s_name == slot:
                if best_data:
                    _write_gw_row(r_idx, best_data)
                else:
                    ws.cell(r_idx, 3).value = "SIN DATOS"
            else:
                # Slot anterior: restaurar si existía en Excel, SQLite o Supabase para ese turno
                prev_saved = existing_sheet_data.get((norm_disp, s_name))
                if prev_saved and prev_saved.get(3) and str(prev_saved.get(3)).strip().upper() != "SIN DATOS":
                    for col_k, col_v in prev_saved.items():
                        ws.cell(r_idx, col_k).value = col_v
                else:
                    hist_row = sqlite_by_slot.get(s_name)
                    if not hist_row:
                        for ck in search_keys:
                            if ck:
                                nk = _norm_key(str(ck))
                                if (nk, s_name) in growatt_slot_telemetry:
                                    hist_row = growatt_slot_telemetry[(nk, s_name)]
                                    break
                    if hist_row:
                        _write_gw_row(r_idx, hist_row)
                    else:
                        ws.cell(r_idx, 3).value = "SIN DATOS"

        # Fila separadora entre inversores
        curr_r += 5


def _pick_best_value(row: dict[str, Any], header: str, provider: str) -> Any:
    h = _norm_key(header)
    if not h:
        return None

    # Campos comunes fecha/hora
    if any(k in h for k in ("fecha", "hora", "timestamp", "tiempo", "marca de tiempo")):
        for k in ("captured_at", "inserted_at", "last_seen_at", "update_time", "time", "marca_de_tiempo"):
            if k in row and row.get(k) is not None:
                return row.get(k)

    # Voltaje
    if "volt" in h:
        pref = []
        if provider == "values":
            pref = ["Inverter_Voltage_V", "Inverter_Voltage", "Inverter Voltage(V)"]
        elif provider == "shinemonitor":
            pref = ["Inverter Voltage(V)", "Inverter_Voltage_V"]
        else:
            pref = ["voltage", "Voltage", "Inverter Voltage(V)"]
        for k in pref:
            if k in row and row.get(k) not in (None, ""):
                return row.get(k)
        for k, v in row.items():
            if "volt" in _norm_key(k):
                return v

    # Match directo por nombre de columna
    for k, v in row.items():
        if _norm_key(k) == h:
            return v
    return None


def _find_slot_spans(ws) -> dict[str, dict[str, Any]]:
    """Detecta spans de columnas por franja horaria.

    Retorna dict slot -> {slot_row, min_col, max_col, header_row}.
    """

    spans: dict[str, dict[str, Any]] = {}
    # tokens normalizados para detección por substring
    slot_tokens = {
        "medianoche": ["medianoche", "media noche"],
        "manana": ["manana", "mañana"],
        "mediodia": ["mediodia", "medio dia", "medio día"],
        "tarde": ["tarde"],
    }

    merged = list(ws.merged_cells.ranges)
    merged_by_cell = {}
    for r in merged:
        for rr in range(r.min_row, r.max_row + 1):
            for cc in range(r.min_col, r.max_col + 1):
                merged_by_cell[(rr, cc)] = r

    max_scan_row = min(ws.max_row, 120)
    for r in range(1, max_scan_row + 1):
        for c in range(1, ws.max_column + 1):
            v = ws.cell(r, c).value
            if not isinstance(v, str):
                continue
            nv = _norm_key(v)
            key = ""
            for k, toks in slot_tokens.items():
                if any(t in nv for t in toks):
                    key = k
                    break
            if not key:
                continue
            if key in spans:
                continue

            mr = merged_by_cell.get((r, c))
            if mr:
                min_c, max_c = mr.min_col, mr.max_col
            else:
                min_c, max_c = c, c

            # header row: primera fila debajo con 2+ strings dentro del span
            header_row = None
            for rr in range(r + 1, min(r + 6, ws.max_row) + 1):
                strings = 0
                for cc in range(min_c, max_c + 1):
                    vv = ws.cell(rr, cc).value
                    if isinstance(vv, str) and _norm_key(vv):
                        strings += 1
                if strings >= 2:
                    header_row = rr
                    break
            spans[key] = {"slot_row": r, "min_col": min_c, "max_col": max_c, "header_row": header_row}
    return spans


def _clear_report_workbook(wb) -> None:
    """Limpia valores de data manteniendo headers y nombres.

    Regla: detecta spans por franja horaria y borra celdas desde data_start hasta el final.
    """

    for sh in wb.sheetnames:
        ws = wb[sh]
        # Layout real de este reporte: columnas Nodo/Hora y data a la derecha.
        if _sheet_is_row_slot_layout(ws):
            for r in range(2, ws.max_row + 1):
                for c in range(3, ws.max_column + 1):
                    cell = ws.cell(r, c)
                    # No se puede asignar a celdas fusionadas (no top-left)
                    try:
                        if isinstance(cell, openpyxl.cell.cell.MergedCell):
                            continue
                    except Exception:
                        pass
                    cell.value = None
            continue

        # Fallback: layouts antiguos por spans (por si se reusa en otras plantillas)
        spans = _find_slot_spans(ws)
        if not spans:
            continue
        any_header = next((s for s in spans.values() if s.get("header_row")), None)
        if not any_header:
            continue
        hr = int(any_header["header_row"])
        name_col = None
        for c in range(1, ws.max_column + 1):
            v = ws.cell(hr, c).value
            if isinstance(v, str):
                nv = _norm_key(v)
                if "planta" in nv or "monitor" in nv or "nombre" in nv:
                    name_col = c
                    break
        for slot, sp in spans.items():
            if not sp.get("header_row"):
                continue
            data_start = int(sp["header_row"]) + 1
            for r in range(data_start, ws.max_row + 1):
                if name_col is not None:
                    nm = ws.cell(r, name_col).value
                    if nm is None or str(nm).strip() == "":
                        pass
                for c in range(int(sp["min_col"]), int(sp["max_col"]) + 1):
                    ws.cell(r, c).value = None


def _generate_or_update_report(*, slot: str) -> Path:
    slot = _canonical_slot(slot)
    if not slot:
        raise ValueError("slot inválido")

    if not REPORT_TEMPLATE.exists():
        raise FileNotFoundError("No existe la plantilla de Excel")

    _ensure_reports_dir()

    # Cargar/crear workbook persistido
    # Si el reporte en disco es de un día anterior, lo borramos/reiniciamos para no arrastrar basura.
    is_report_from_today = False
    if REPORT_PATH.exists():
        try:
            st = REPORT_PATH.stat()
            mtime_date = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d")
            local_today = datetime.now().strftime("%Y-%m-%d")
            utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            allowed = {local_today, utc_today}
            try:
                from zoneinfo import ZoneInfo
                allowed.add(datetime.now(ZoneInfo("America/Caracas")).strftime("%Y-%m-%d"))
            except Exception:
                pass
            if mtime_date in allowed:
                is_report_from_today = True
        except Exception:
            pass

    if REPORT_PATH.exists() and is_report_from_today:
        wb = openpyxl.load_workbook(REPORT_PATH)
    else:
        wb = openpyxl.load_workbook(REPORT_TEMPLATE)
        # Al crear por primera vez, limpiamos data para partir de un layout vacío.
        _clear_report_workbook(wb)
        wb.save(REPORT_PATH)

    # Construir mapas de nombres (reservados para compatibilidad con layouts previos)
    values_map = _load_values_name_to_table()
    growatt_map = _load_growatt_name_to_table()

    db_values = _provider_db_name("values")
    db_growatt = _provider_db_name("growatt")
    db_sm = _provider_db_name("shinemonitor")
    dbs = {d["name"] for d in _list_sqlite_files()}

    conn_values = _sqlite_open_by_name(db_values) if (db_values and db_values in dbs) else None
    conn_growatt = _sqlite_open_by_name(db_growatt) if (db_growatt and db_growatt in dbs) else None
    conn_sm = _sqlite_open_by_name(db_sm) if (db_sm and db_sm in dbs) else None
    sm_plants_map = _shinemonitor_plants(conn_sm) if conn_sm else {}

    try:
        # ShineMonitor: llenar por layout real (filas por Hora) desde Supabase o BD
        if "Shine Monitor" in wb.sheetnames:
            _update_report_shinemonitor_sheet(ws=wb["Shine Monitor"], conn_sm=conn_sm, slot=slot)

        # Values: llenar basado en Supabase o BD
        if "Values" in wb.sheetnames:
            _update_report_values_sheet(ws=wb["Values"], conn_values=conn_values, slot=slot)

        # Growatt: llenar basado en Supabase o BD
        gw_sheet = next((wb[s] for s in wb.sheetnames if s.strip().lower() in ("growhatt", "growatt")), None)
        if gw_sheet is not None:
            _update_report_growatt_sheet(ws=gw_sheet, conn_growatt=conn_growatt, slot=slot)

        # Auditoría de Excel y BD: deduplicar y purgar inversores repetidos o sin data
        for sh_name in list(wb.sheetnames):
            try:
                _audit_and_purge_excel_sheet(wb[sh_name], purge_no_data=True)
            except Exception:
                pass

        # Estilo (todas las hojas existentes del reporte)
        for sh_name in list(wb.sheetnames):
            try:
                _style_report_sheet(wb[sh_name])
            except Exception:
                continue

        wb.save(REPORT_PATH)
        
        # Subir reporte actualizado a Supabase Storage (si está configurado)
        try:
            from providers.supabase_client import get_supabase
            sb = get_supabase()
            if sb.is_enabled():
                sb.upload_report_file(REPORT_PATH, REPORT_FILENAME)
        except Exception:
            pass
    finally:
        try:
            if conn_values:
                conn_values.close()
        except Exception:
            pass
        try:
            if conn_growatt:
                conn_growatt.close()
        except Exception:
            pass
        try:
            if conn_sm:
                conn_sm.close()
        except Exception:
            pass

    meta = _report_meta_load()
    meta["last_slot"] = slot
    meta["updated_at"] = time.time()
    _report_meta_save(meta)
    return REPORT_PATH


def _clear_report() -> None:
    if not REPORT_TEMPLATE.exists():
        raise FileNotFoundError("No existe la plantilla de Excel")
    _ensure_reports_dir()
    wb = openpyxl.load_workbook(REPORT_TEMPLATE)
    _clear_report_workbook(wb)
    wb.save(REPORT_PATH)
    meta = _report_meta_load()
    meta["cleared_at"] = time.time()
    meta["updated_at"] = time.time()
    meta["last_slot"] = None
    _report_meta_save(meta)


def _seconds_until_2359(now: float | None = None) -> float:
    now_ts = time.time() if now is None else float(now)
    dt = datetime.fromtimestamp(now_ts)
    target = datetime(dt.year, dt.month, dt.day, 23, 59, 0)
    if target <= dt:
        target = target + timedelta(days=1)
    return max(5.0, (target - dt).total_seconds())


def _report_daily_reset_loop() -> None:
    while True:
        try:
            time.sleep(_seconds_until_2359())
            with _report_lock:
                _clear_report()
        except Exception:
            time.sleep(60)


def _ensure_report_reset_thread() -> None:
    global _report_reset_thread_started
    if _report_reset_thread_started:
        return
    _report_reset_thread_started = True
    threading.Thread(target=_report_daily_reset_loop, daemon=True).start()


def _render_report_html_view(slot: str = "", autoprint: bool = False) -> str:
    """Genera una vista HTML profesional optimizada para impresión y descarga a PDF del reporte Excel."""
    slot = _canonical_slot(slot) or "manana"
    slot_label = _slot_label_excel(slot) or "Mañana"

    with _report_lock:
        try:
            _generate_or_update_report(slot=slot)
        except Exception:
            pass

    if not REPORT_PATH.exists():
        return "<html><body><h2>Reporte no disponible todavía</h2><p>No se encontró el archivo de reporte.</p></body></html>"

    try:
        wb = openpyxl.load_workbook(REPORT_PATH, data_only=True)
    except Exception as e:
        return f"<html><body><h2>Error cargando reporte</h2><p>{e}</p></body></html>"

    now_str = datetime.now().strftime("%d/%m/%Y %I:%M %p")

    sheets_html = []
    sheet_order = ["Shine Monitor", "Growhatt", "Values"]
    all_sheets = [s for s in sheet_order if s in wb.sheetnames] + [s for s in wb.sheetnames if s not in sheet_order]

    for sname in all_sheets:
        ws = wb[sname]
        if ws.max_row is None or ws.max_row <= 1:
            continue

        headers = []
        for c in range(1, ws.max_column + 1):
            val = ws.cell(1, c).value
            if val is not None:
                headers.append((c, str(val).strip()))
        if not headers:
            continue

        th_html = "".join(f"<th>{html.escape(h[1])}</th>" for h in headers)
        thead = f"<thead><tr>{th_html}</tr></thead>"

        tbody_rows = []
        for r in range(2, ws.max_row + 1):
            cells_vals = [ws.cell(r, h[0]).value for h in headers]
            if all(v is None or str(v).strip() == "" for v in cells_vals):
                continue

            tds = []
            is_offgrid = False
            for h in headers:
                c = h[0]
                val = ws.cell(r, c).value
                val_str = "" if val is None else str(val).strip()
                if "offgrid" in val_str.lower():
                    is_offgrid = True

                badge = ""
                if val_str in ("SIN DATOS", "NO_DATA"):
                    badge = f'<span class="badge-nodata">{html.escape(val_str)}</span>'
                elif val_str.lower() == "normal":
                    badge = f'<span class="badge-normal">{html.escape(val_str)}</span>'
                elif "offgrid" in val_str.lower():
                    badge = f'<span class="badge-offgrid">{html.escape(val_str)}</span>'
                else:
                    badge = html.escape(val_str)

                tds.append(f"<td>{badge}</td>")

            row_cls = "offgrid-row" if is_offgrid else ""
            tbody_rows.append(f'<tr class="{row_cls}">{"".join(tds)}</tr>')

        tbody = f"<tbody>{''.join(tbody_rows)}</tbody>"
        table_html = f"""
        <div class="sheet-section">
            <div class="sheet-title">📊 {html.escape(sname)}</div>
            <div class="table-wrapper">
                <table class="report-table">
                    {thead}
                    {tbody}
                </table>
            </div>
        </div>
        """
        sheets_html.append(table_html)

    autoprint_script = ""
    if autoprint:
        autoprint_script = """
        <script>
            window.addEventListener('load', () => {
                setTimeout(() => { window.print(); }, 700);
            });
        </script>
        """

    full_html = f"""<!doctype html>
<html lang="es">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Reporte Monitores Eléctricos - {slot_label}</title>
    <link rel="icon" href="/rayo.ico" type="image/x-icon">
    <style>
        * {{ box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            background: #0f172a;
            color: #f1f5f9;
            margin: 0; max-width: 100%; overflow-x: hidden; box-sizing: border-box;
            padding: 16px;
            font-size: 11px;
        }}
        .no-print {{
            display: flex; flex-wrap: wrap; gap: 10px;
            justify-content: space-between;
            align-items: center;
            background: #1e293b;
            padding: 12px 20px;
            border-radius: 10px;
            border: 1px solid rgba(255,255,255,0.1);
            margin-bottom: 24px;
            box-shadow: 0 4px 12px rgba(0,0,0,0.3);
        }}
        .no-print h2 {{ margin: 0; font-size: 1rem; color: #38bdf8; display: flex; align-items: center; gap: 8px; }}
        .btn-group {{ display: flex; gap: 10px; flex-wrap: wrap; }}
        .btn {{
            background: #3b82f6;
            color: #fff;
            border: none;
            padding: 8px 16px;
            border-radius: 6px;
            font-weight: 600;
            cursor: pointer;
            text-decoration: none;
            display: inline-flex;
            align-items: center;
            gap: 6px;
            font-size: 0.85rem;
        }}
        .btn:hover {{ background: #2563eb; }}
        .btn-green {{ background: #10b981; }}
        .btn-green:hover {{ background: #059669; }}
        .btn-close {{ background: #475569; }}
        .btn-close:hover {{ background: #334155; }}
        
        .header-box {{
            background: #1e293b;
            border: 1px solid rgba(255,255,255,0.1);
            border-radius: 10px;
            padding: 16px 20px;
            margin-bottom: 24px;
            display: flex; flex-wrap: wrap; gap: 10px;
            justify-content: space-between;
            align-items: center;
        }}
        .header-title {{ font-size: 1.25rem; font-weight: 700; color: #f8fafc; letter-spacing: 0.5px; }}
        .header-meta {{ color: #94a3b8; font-size: 0.85rem; text-align: right; }}
        .slot-pill {{ background: rgba(59, 130, 246, 0.2); color: #60a5fa; border: 1px solid rgba(59, 130, 246, 0.4); padding: 4px 10px; border-radius: 20px; font-weight: 600; display: inline-block; margin-top: 4px; }}

        .sheet-section {{
            background: #1e293b;
            border: 1px solid rgba(255,255,255,0.1);
            border-radius: 10px;
            margin-bottom: 28px;
            overflow: hidden;
            box-shadow: 0 4px 16px rgba(0,0,0,0.2);
            page-break-after: always;
        }}
        .sheet-title {{
            background: #334155;
            color: #f8fafc;
            padding: 12px 18px;
            font-size: 1.05rem;
            font-weight: 700;
            border-bottom: 2px solid #3b82f6;
        }}
        .table-wrapper {{
            width: 100%;
            overflow-x: auto;
        }}
        .report-table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 0.72rem;
            white-space: nowrap;
        }}
        .report-table th {{
            background: #0f172a;
            color: #94a3b8;
            font-weight: 600;
            text-transform: uppercase;
            padding: 8px 10px;
            border: 1px solid #334155;
            text-align: left;
            position: sticky;
            top: 0;
        }}
        .report-table td {{
            padding: 6px 10px;
            border: 1px solid #334155;
            color: #e2e8f0;
        }}
        .report-table tr:nth-child(even) {{ background: rgba(255,255,255,0.02); }}
        .report-table tr:hover {{ background: rgba(255,255,255,0.05); }}
        .offgrid-row {{ background: rgba(234, 179, 8, 0.18) !important; }}
        .badge-nodata {{ color: #94a3b8; font-style: italic; }}
        .badge-normal {{ color: #10b981; font-weight: 600; }}
        .badge-offgrid {{ color: #eab308; font-weight: 700; }}
        .footer-note {{
            text-align: center;
            color: #64748b;
            font-size: 0.75rem;
            margin-top: 24px;
            padding-top: 16px;
            border-top: 1px solid #334155;
        }}

        @media print {{
            @page {{ size: landscape; margin: 8mm; }}
            body {{
                background: #fff !important;
                color: #000 !important;
                padding: 0 !important;
                font-size: 8pt !important;
            }}
            .no-print {{ display: none !important; }}
            .header-box {{
                background: #f8fafc !important;
                border: 1px solid #ccc !important;
                color: #000 !important;
                box-shadow: none !important;
                margin-bottom: 12px !important;
                padding: 10px !important;
            }}
            .header-title {{ color: #000 !important; font-size: 14pt !important; }}
            .header-meta {{ color: #333 !important; }}
            .slot-pill {{ background: #e2e8f0 !important; color: #000 !important; border: 1px solid #999 !important; }}
            .sheet-section {{ background: #fff !important; border: 1px solid #999 !important; box-shadow: none !important; margin-bottom: 16px !important; page-break-after: always; }}
            .sheet-title {{ background: #e2e8f0 !important; color: #000 !important; border-bottom: 2px solid #000 !important; font-size: 11pt !important; }}
            .report-table {{ font-size: 6.5pt !important; }}
            .report-table th {{ background: #e2e8f0 !important; color: #000 !important; border: 1px solid #999 !important; }}
            .report-table td {{ border: 1px solid #ccc !important; color: #000 !important; }}
            .offgrid-row {{ background: #fef08a !important; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
            .footer-note {{ color: #555 !important; border-top: 1px solid #ccc !important; }}
        }}
    </style>
</head>
<body>
    <div class="no-print">
        <h2>⚡ Vista de Impresión / Guardar PDF</h2>
        <div class="btn-group">
            <button class="btn" onclick="window.print()">🖨️ Imprimir / Guardar PDF</button>
            <a href="/api/report/download?slot={slot}" class="btn btn-green">📊 Descargar Excel (.xlsx)</a>
            <!-- Creado por Luis G. -->
            <button class="btn btn-close" onclick="window.close()">✕ Cerrar</button>
        </div>
    </div>

    <div class="header-box">
        <div>
            <div class="header-title">⚡ VOLTGUARD — REPORTE CONSOLIDADO</div>
            <div style="font-size: 0.85rem; color: #94a3b8; margin-top: 4px;">Sistema de Monitoreo Eléctrico e Inversores</div>
        </div>
        <div class="header-meta">
            <div><strong>Turno:</strong> <span class="slot-pill">{slot_label}</span></div>
            <div style="margin-top: 6px;">📅 Generado: {now_str}</div>
        </div>
    </div>

    {''.join(sheets_html)}

    <div class="footer-note">
        Programa hecho por Duvelis Huiza y el Lic. Luis G. &copy; {datetime.now().year} Voltguard.
    </div>

    {autoprint_script}
</body>
</html>"""
    return full_html


def _events_file(provider: str) -> Path:
    return STORAGE_DIR / f"plant-events-{provider}.jsonl"







def _append_plant_event(*, provider: str, plant_id: str, outcome: str, ts: float) -> None:
    """Guarda un evento por planta para graficar Plantas/Hora.

    outcome: 'ok' | 'fail'
    """

    if not plant_id:
        return
    if outcome not in ("ok", "fail"):
        return
    try:
        _ensure_storage()
        path = _events_file(provider)
        rec = {"ts": float(ts), "provider": provider, "plant_id": str(plant_id), "outcome": outcome}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        return


def _load_events_last_24h(provider: str, now: float) -> list[dict[str, Any]]:
    path = _events_file(provider)
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    min_ts = now - 24 * 3600
    try:
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except Exception:
                continue
            outcome = rec.get("outcome", "")
            if outcome not in ("ok", "fail"):
                continue
            try:
                ts = float(rec.get("ts"))
            except Exception:
                continue
            if ts < min_ts or ts > now + 5:
                continue
            out.append(rec)
    except Exception:
        return []
    return out


def _base_plant_name(p: str) -> str:
    if not p:
        return ""
    s = str(p).strip()
    s = re.sub(r"\s+[A-Z0-9]{8,15}$", "", s).strip()
    return s


def _has_real_metric_value(val: Any) -> bool:
    if val is None:
        return False
    s = str(val).strip()
    if not s:
        return False
    invalid = {
        "sin datos", "no_data", "no_table", "no_inverter", "n/a", "none", "null",
        "-", "-v", "-/-v", "-a", "-/-a", "-v/-hz", "-/-hz"
    }  # Creado por Luis G.
    if s.lower() in invalid:
        return False
    if s in ("0/0V", "0/0A", "-/-V", "-/-A"):
        return False
    return any(c.isdigit() for c in s)


def _audit_and_purge_excel_sheet(ws, purge_no_data: bool = True) -> None:
    """Audita y purga inversores repetidos y sin datos en una hoja de Excel.
    
    1. Agrupa por bloques de planta (4 filas de horarios por planta).
    2. Si detecta plantas duplicadas (por nombre base), fusiona datos y elimina el duplicado redundante.
    3. Si purge_no_data=True y existen plantas con datos, elimina bloques de inversores sin ninguna medición.
    4. Limpia rangos combinados y re-combina ordenadamente la columna 1.
    """
    if not ws or ws.max_row <= 1:
        return

    # 1. Identificar bloques de planta
    blocks: list[dict[str, Any]] = []
    curr_plant = ""
    curr_start = 2
    curr_rows: list[int] = []

    for r in range(2, ws.max_row + 1):
        p_val = ws.cell(r, 1).value
        p_str = str(p_val).strip() if p_val is not None else ""

        if p_str and p_str != curr_plant:
            if curr_plant and curr_rows:
                blocks.append({
                    "plant": curr_plant,
                    "base": _base_plant_name(curr_plant),
                    "norm_base": _norm_key(_base_plant_name(curr_plant)),
                    "start_row": curr_start,
                    "rows": list(curr_rows)
                })
            curr_plant = p_str
            curr_start = r
            curr_rows = [r]
        else:
            if curr_plant:
                curr_rows.append(r)

    if curr_plant and curr_rows:
        blocks.append({
            "plant": curr_plant,
            "base": _base_plant_name(curr_plant),
            "norm_base": _norm_key(_base_plant_name(curr_plant)),
            "start_row": curr_start,
            "rows": list(curr_rows)
        })

    if not blocks:
        return

    # Evaluar métricas reales en cada bloque
    for b in blocks:
        valid_cnt = 0
        for r_idx in b["rows"]:
            for c in range(3, ws.max_column + 1):
                if _has_real_metric_value(ws.cell(r_idx, c).value):
                    valid_cnt += 1
        b["valid_count"] = valid_cnt
        b["has_data"] = valid_cnt > 0

    total_with_data = sum(1 for b in blocks if b["has_data"])
    is_growatt_sheet = str(getattr(ws, "title", "")).lower() in ("growhatt", "growatt")

    # 2. Deduplicación por norm_base (eliminar inversores repetidos)
    by_base: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for b in blocks:
        # En Growatt cada inversor físico con serial distinto es independiente
        grp_key = _norm_key(b["plant"]) if is_growatt_sheet else b["norm_base"]
        by_base[grp_key].append(b)

    rows_to_delete: set[int] = set()

    for n_base, b_list in by_base.items():
        if len(b_list) > 1:
            b_list_sorted = sorted(b_list, key=lambda x: (1 if x["has_data"] else 0, x["valid_count"]), reverse=True)
            keeper = b_list_sorted[0]
            for discarded in b_list_sorted[1:]:
                # Fusionar métricas útiles del duplicado hacia el keeper
                for r_disc, r_keep in zip(discarded["rows"], keeper["rows"]):
                    for c in range(3, ws.max_column + 1):
                        v_keep = ws.cell(r_keep, c).value
                        v_disc = ws.cell(r_disc, c).value
                        if not _has_real_metric_value(v_keep) and _has_real_metric_value(v_disc):
                            ws.cell(r_keep, c).value = v_disc
                for r in discarded["rows"]:
                    rows_to_delete.add(r)

    # 3. Eliminar plantas completamente sin datos si existen plantas con mediciones en la hoja (excepto plantas base esenciales del sistema)
    core_protected = {
        "ultimas noticias", "monte cristo", "antimano", "provemed", "porlamar", "casanay", "vegas", "petar"
    }
    if purge_no_data and total_with_data > 0:
        for b in blocks:
            # En la hoja Growatt nunca purgar los nodos principales requeridos por el cliente
            if is_growatt_sheet:
                nb = b.get("norm_base", "")
                if any(cp in nb for cp in core_protected):
                    continue
            if not b["has_data"] and b["start_row"] not in rows_to_delete:
                for r in b["rows"]:
                    rows_to_delete.add(r)

    if not rows_to_delete:
        return

    # Descombinar celdas antes de borrar filas
    for rng in list(getattr(ws, "merged_cells", []).ranges):
        try:
            ws.unmerge_cells(str(rng))
        except Exception:
            pass

    # Borrar filas de abajo hacia arriba de forma segura
    for r in sorted(rows_to_delete, reverse=True):
        try:
            ws.delete_rows(r, 1)
        except Exception:
            pass

    # Re-combinar columna 1 (Planta) sobre sus filas correspondientes
    r = 2
    while r <= ws.max_row:
        p_val = ws.cell(r, 1).value
        if p_val and str(p_val).strip():
            end_r = r
            while end_r + 1 <= ws.max_row and (ws.cell(end_r + 1, 1).value is None or str(ws.cell(end_r + 1, 1).value).strip() == ""):
                end_r += 1
            if end_r > r:
                try:
                    ws.merge_cells(start_row=r, start_column=1, end_row=end_r, end_column=1)
                except Exception:
                    pass
            r = end_r + 1
        else:
            r += 1


_re_sm_plant = re.compile(r"\bPlant\s+(\d+)\b", re.IGNORECASE)
_re_sm_fail = re.compile(r"\b(NO_TABLE|NO_TAB|NO_DATA|NO_DATA_TODAY)\b|Sin\s+datos\s+hoy", re.IGNORECASE)

_re_gw_plant = re.compile(r"\bPlanta\s+(\d+)\s*/\s*(\d+)\b", re.IGNORECASE)
_re_gw_ok = re.compile(r"SQLite[:\s]+insertado|\bOK:\s*(?:Planta\s+\d+\s*/\s*\d+\s*:\s*)?SQLite|\[OK\]", re.IGNORECASE)
_re_gw_err = re.compile(r"\b(ERROR|EXCEPTION|Traceback)\b|no\s+devolvi[oó]\s+datos\s+v[aá]lidos", re.IGNORECASE)

_re_vals_item = re.compile(r"^\[(\d+)\s*/\s*(\d+)\]", re.IGNORECASE)
_re_vals_ok = re.compile(r"Dato enviado correctamente a la Base de datos", re.IGNORECASE)
_re_vals_nodata = re.compile(r"\bNO DATA:", re.IGNORECASE)
_re_vals_warn_retry = re.compile(r"\bWARN:\s*fallo\s+intento\b|\breintento\b", re.IGNORECASE)
_re_vals_err = re.compile(r"\bERROR:\b", re.IGNORECASE)

_re_sm_item = re.compile(r"Plant\s+(\d+)", re.IGNORECASE)
_re_sm_no_inv = re.compile(r"\bNO_INVERTER\b", re.IGNORECASE)
_re_sm_ok = re.compile(r"->\s*OK\b|\[OK\]\s*Plant\s+(\d+)", re.IGNORECASE)


def _parse_shinemonitor_fail_plants_full(log_path: Path) -> set[str]:
    fails: set[str] = set()
    try:
        if not log_path.exists():
            return fails
        txt = log_path.read_text(encoding="utf-8", errors="ignore")
        current_plant: str | None = None
        for line in txt.splitlines():
            m = _re_sm_plant.search(line)
            if m:
                current_plant = m.group(1)
            if _re_sm_fail.search(line):
                if m:
                    fails.add(m.group(1))
                elif current_plant:
                    fails.add(current_plant)
    except Exception:
        return fails
    return fails


def _parse_shinemonitor_fail_plants_incremental(job: Job) -> set[str]:
    """Devuelve plant_ids marcadas como fallo (NO_TABLE/NO_TAB/Sin datos hoy) desde el log.

    Lee incrementalmente desde job.log_parse_pos para no re-scanear todo el archivo.
    Mantiene un conjunto acumulado en job.sm_fail_plants.
    """
    if not hasattr(job, "sm_fail_plants") or job.sm_fail_plants is None:
        job.sm_fail_plants = set()

    try:
        path = job.log_path
        if not path.exists():
            return job.sm_fail_plants
        size = path.stat().st_size
        start = int(job.log_parse_pos or 0)
        if start < 0 or start > size:
            start = 0

        with path.open("r", encoding="utf-8", errors="ignore") as f:
            f.seek(start)
            chunk = f.read()
            job.log_parse_pos = f.tell()

        current_plant: str | None = getattr(job, "_last_sm_plant", None)
        for line in chunk.splitlines():
            m = _re_sm_plant.search(line)
            if m:
                current_plant = m.group(1)
                job._last_sm_plant = current_plant

            if _re_sm_fail.search(line):
                # Si la misma línea contiene "Plant <ID>", priorizar ese ID
                if m:
                    job.sm_fail_plants.add(m.group(1))
                elif current_plant:
                    job.sm_fail_plants.add(current_plant)
    except Exception:
        pass
    return job.sm_fail_plants


def _hour_bucket(ts: float) -> int:
    return int(ts // 3600) * 3600


def _network_load_series(provider: str) -> dict[str, Any]:
    now = time.time()
    events = _load_events_last_24h(provider, now)

    # 24 buckets: hora actual hacia atrás
    end_hour = _hour_bucket(now)
    hours = [end_hour - i * 3600 for i in reversed(range(24))]
    counts_ok: dict[int, int] = {h: 0 for h in hours}
    counts_fail: dict[int, int] = {h: 0 for h in hours}

    for rec in events:
        try:
            ts = float(rec["ts"])
        except Exception:
            continue
        h = _hour_bucket(ts)
        outcome = rec.get("outcome", "ok")
        if h in counts_ok:
            if outcome == "ok":
                counts_ok[h] += 1
            elif outcome == "fail":
                counts_fail[h] += 1

    total_ok = sum(counts_ok.values())
    total_fail = sum(counts_fail.values())

    series = [
        {
            "hour": h,
            "ok": int(counts_ok.get(h, 0)),
            "fail": int(counts_fail.get(h, 0)),
            "label": time.strftime("%H:%M", time.localtime(h)),
        }
        for h in hours
    ]
    return {
        "provider": provider,
        "series": series,
        "total_ok": total_ok,
        "total_fail": total_fail,
        "updated_at": now,
    }


def _provider_db_name(provider: str) -> str | None:
    if provider == "growatt":
        return "Voltage Growatt.sqlite"
    if provider == "shinemonitor":
        return "Voltage  Shinemonitor.sqlite"
    if provider == "values":
        return "Voltage  Values.sqlite"
    return None


def _provider_expected_tables(conn: sqlite3.Connection, provider: str) -> list[str]:
    if provider == "growatt":
        return [t for t in _sqlite_tables(conn) if t.startswith("g_")]

    if provider == "shinemonitor":
        try:
            rows = conn.execute("SELECT table_name FROM meta_devices ORDER BY table_name").fetchall()
            return [str(r[0]) for r in rows if r and r[0]]
        except Exception:
            return []

    if provider == "values":
        try:
            rows = conn.execute("SELECT table_name FROM meta_monitors ORDER BY table_name").fetchall()
            return [str(r[0]) for r in rows if r and r[0]]
        except Exception:
            return []

    return []


def _grid_targets_from_storage(provider: str) -> list[str]:
    """Targets para el Status Grid, independientemente de SQLite.

    Devuelve una lista estable de IDs (string) para pintar celdas en el dashboard.
    - growatt: indices 1..N (según growatt-plants.json)
    - values: indices 1..N (según values-monitors.json)
    - shinemonitor: plant_id (según shinemonitor-plants.json)
    """

    try:
        if provider == "growatt":
            path = STORAGE_DIR / "growatt-dashboard.json"
            if not path.exists():
                path = STORAGE_DIR / "growatt-plants.json"
                if not path.exists():
                    return []
            data = json.loads(path.read_text(encoding="utf-8", errors="ignore") or "{}")
            plants = data.get("plants") or data.get("dropdown_plants") or data.get("visited") or []
            n = len(plants) if isinstance(plants, list) else 0
            return [str(i) for i in range(1, n + 1)]

        if provider == "values":
            path = STORAGE_DIR / "values-monitors.json"
            if not path.exists():
                return []
            data = json.loads(path.read_text(encoding="utf-8", errors="ignore") or "{}")
            n = int(data.get("count") or 0)
            if n <= 0 and isinstance(data.get("monitors"), list):
                n = len(data.get("monitors") or [])
            return [str(i) for i in range(1, n + 1)]

        if provider == "shinemonitor":
            path = STORAGE_DIR / "shinemonitor-plants.json"
            if not path.exists():
                return []
            data = json.loads(path.read_text(encoding="utf-8", errors="ignore") or "{}")
            plants = data.get("plants") or []
            out: list[str] = []
            if isinstance(plants, list):
                for p in plants:
                    try:
                        pid = str((p or {}).get("plant_id") or "").strip()
                    except Exception:
                        pid = ""
                    if pid:
                        out.append(pid)
            return out
    except Exception:
        return []

    return []


def _grid_target_names_from_storage(provider: str) -> dict[str, str]:
    """Mapea target_id (string) -> nombre legible para el Status Grid."""

    out: dict[str, str] = {}
    try:
        if provider == "growatt":
            path = STORAGE_DIR / "growatt-dashboard.json"
            if not path.exists():
                path = STORAGE_DIR / "growatt-plants.json"
                if not path.exists():
                    return {}
            data = json.loads(path.read_text(encoding="utf-8", errors="ignore") or "{}")
            plants = data.get("plants") or data.get("dropdown_plants") or data.get("visited") or []
            if not isinstance(plants, list):
                return {}
            for i, p in enumerate(plants, start=1):
                try:
                    if isinstance(p, dict):
                        name = str(p.get("name") or "").strip()
                    else:
                        name = str(p).strip()
                except Exception:
                    name = ""
                if name:
                    out[str(i)] = name
            return out

        if provider == "values":
            path = STORAGE_DIR / "values-monitors.json"
            if not path.exists():
                return {}
            data = json.loads(path.read_text(encoding="utf-8", errors="ignore") or "{}")
            monitors = data.get("monitors") or []
            if not isinstance(monitors, list):
                return {}
            for i, m in enumerate(monitors, start=1):
                try:
                    name = str((m or {}).get("name") or "").strip()
                except Exception:
                    name = ""
                if name:
                    out[str(i)] = name
            return out

        if provider == "shinemonitor":
            path = STORAGE_DIR / "shinemonitor-plants.json"
            if not path.exists():
                return {}
            data = json.loads(path.read_text(encoding="utf-8", errors="ignore") or "{}")
            plants = data.get("plants") or []
            if not isinstance(plants, list):
                return {}
            for p in plants:
                try:
                    pid = str((p or {}).get("plant_id") or "").strip()
                    name = str((p or {}).get("name") or "").strip()
                except Exception:
                    pid, name = "", ""
                if pid and name:
                    out[pid] = name
            return out
    except Exception:
        return {}

    return {}


def _grid_set_status(job: Job, key: str, status: str) -> None:
    if not key:
        return
    prev = (job.grid_status.get(key) or "pending").strip()

    # No degradar un OK a estados peores.
    if prev == "ok" and status in ("pending", "retry", "fail"):
        return

    if status not in ("pending", "ok", "fail", "retry"):
        status = "pending"
    job.grid_status[key] = status


def _grid_switch_current(job: Job, new_key: str) -> None:
    """Al cambiar al siguiente target, cerrar el anterior si quedó en retry."""

    if not new_key:
        return

    if job.grid_current and job.grid_current != new_key:
        prev = (job.grid_status.get(job.grid_current) or "pending").strip()
        if prev == "retry":
            job.grid_status[job.grid_current] = "fail"

    # Si vuelve a empezar el mismo target y venía fallando, marcar retry.
    if job.grid_current == new_key:
        prev = (job.grid_status.get(new_key) or "pending").strip()
        if prev in ("fail", "retry"):
            _grid_set_status(job, new_key, "retry")

    job.grid_current = new_key
    job.grid_status.setdefault(new_key, "pending")


def _shinemonitor_plant_ok_since_baseline(
    *,
    conn: sqlite3.Connection,
    plant_id: str,
    baseline: dict[str, int] | None,
    plants_map: dict[str, list[str]],
) -> bool | None:
    """True si la planta insertó alguna fila OK (y con voltaje) desde baseline.

    Devuelve None si no hay datos para evaluar.
    """

    if not baseline or not plants_map:
        return None
    tables = plants_map.get(str(plant_id)) or []
    if not tables:
        return None
    for t in tables:
        base_id = int((baseline.get(t) if isinstance(baseline, dict) else 0) or 0)
        cur_id = _sqlite_max_ok_voltage_id(conn, t, "Inverter Voltage(V)")
        if cur_id > base_id:
            return True
    return False


def _shinemonitor_plant_status_from_db(
    *,
    conn: sqlite3.Connection,
    plant_id: str,
    plants_map: dict[str, list[str]],
) -> str:
    """Devuelve status por planta basado en la última fila real en SQLite.

    Reglas:
    - OK si alguna tabla del plant tiene última fila status='OK' y voltaje parseable.
    - FAIL si existe al menos una fila pero ninguna cumple OK.
    - PENDING si no hay filas en ninguna tabla.

    Esto evita falsos rojos por mensajes transitorios del UI/log.
    """

    tables = plants_map.get(str(plant_id)) or []
    if not tables:
        return "pending"

    any_row = False
    any_ok = False

    for t in tables:
        try:
            row = conn.execute(
                f'SELECT status, "Inverter Voltage(V)" FROM "{t}" ORDER BY id DESC LIMIT 1'
            ).fetchone()
        except Exception:
            continue

        if not row:
            continue

        any_row = True
        st = str(row[0] or "").strip().upper()
        volt = row[1]
        if st == "OK" and _parse_float(volt) is not None:
            any_ok = True
            break

    if any_ok:
        return "ok"
    if any_row:
        return "fail"
    return "pending"


def _shinemonitor_latest_event_status(
    *,
    conn: sqlite3.Connection,
    plant_id: str,
) -> str | None:
    """Último status registrado en plant_events para esa planta."""

    try:
        row = conn.execute(
            "SELECT status FROM plant_events WHERE plant_id=? ORDER BY id DESC LIMIT 1",
            (str(plant_id),),
        ).fetchone()
        if not row:
            return None
        st = str(row[0] or "").strip()
        return st or None
    except Exception:
        return None


def _update_job_live_grid(provider: str, job: Job) -> None:
    """Parsea incrementalmente el log y actualiza job.grid_status.

    Estados:
    - pending: gris (no iniciado o sin resultado)
    - retry: amarillo (reintento en curso)
    - ok: verde
    - fail: rojo
    """

    try:
        path = job.log_path
        if not path.exists():
            return
        size = path.stat().st_size
        start = int(job.grid_parse_pos or 0)
        if start < 0 or start > size:
            start = 0

        with path.open("r", encoding="utf-8", errors="ignore") as f:
            f.seek(start)
            chunk = f.read()
            job.grid_parse_pos = f.tell()

        if not chunk:
            return

        # ShineMonitor: para evaluar OK real necesitamos mapa plant->tablas.
        sm_plants_map: dict[str, list[str]] = {}
        sm_conn: sqlite3.Connection | None = None
        baseline = job.baseline_max_id if isinstance(job.baseline_max_id, dict) else None

        if provider == "shinemonitor" and baseline is not None:
            db_name = _provider_db_name("shinemonitor")
            dbs = {d["name"] for d in _list_sqlite_files()}
            if db_name and db_name in dbs:
                try:
                    sm_conn = _sqlite_open_by_name(db_name)
                    sm_plants_map = _shinemonitor_plants(sm_conn)
                except Exception:
                    sm_conn = None
                    sm_plants_map = {}

        try:
            for line in chunk.splitlines():
                line = line.rstrip("\n")

                if provider == "growatt":
                    m = _re_gw_plant.search(line)
                    if m:
                        idx = str(int(m.group(1)))
                        _grid_switch_current(job, idx)

                    if _re_gw_ok.search(line):
                        pid = job.grid_current
                        if m:
                            pid = str(int(m.group(1)))
                        if pid:
                            _grid_set_status(job, pid, "ok")
                        continue

                    if _re_gw_err.search(line) and job.grid_current:
                        _grid_set_status(job, job.grid_current, "fail")
                        continue

                elif provider == "values":
                    m = _re_vals_item.search(line)
                    if m:
                        idx = str(int(m.group(1)))
                        _grid_switch_current(job, idx)
                        continue

                    # NO DATA debe evaluarse ANTES que OK, porque el scraper
                    # puede imprimir ambos (NO DATA + Dato enviado con 0 columnas).
                    if _re_vals_nodata.search(line) and job.grid_current:
                        _grid_set_status(job, job.grid_current, "fail")
                        continue

                    if _re_vals_ok.search(line) and job.grid_current:
                        # Solo marcar OK si no fue previamente marcado como fail
                        # (por NO DATA en este mismo monitor).
                        cur = (job.grid_status.get(job.grid_current) or "pending").strip()
                        if cur != "fail":
                            _grid_set_status(job, job.grid_current, "ok")
                        continue

                    if _re_vals_warn_retry.search(line) and job.grid_current:
                        _grid_set_status(job, job.grid_current, "retry")
                        continue

                    if _re_vals_err.search(line) and job.grid_current:
                        # Si el log ya está en ERROR para este monitor, lo dejamos como retry
                        # (si hubo WARN) o fail si no hay señal de reintento.
                        cur = (job.grid_status.get(job.grid_current) or "pending").strip()
                        if cur != "retry":
                            _grid_set_status(job, job.grid_current, "fail")
                        continue

                elif provider == "shinemonitor":
                    m_item = _re_sm_item.search(line)
                    if m_item:
                        plant_id = str(m_item.group(1))

                        # Al entrar en una nueva planta, evaluar la anterior contra SQLite.
                        prev = job.grid_current
                        if prev and prev != plant_id and sm_conn is not None:
                            try:
                                ok = _shinemonitor_plant_ok_since_baseline(
                                    conn=sm_conn,
                                    plant_id=prev,
                                    baseline=baseline,
                                    plants_map=sm_plants_map,
                                )
                                if ok is True:
                                    _grid_set_status(job, prev, "ok")
                                elif ok is False:
                                    if (job.grid_status.get(prev) or "pending") not in ("fail",):
                                        _grid_set_status(job, prev, "fail")
                            except Exception:
                                pass

                        _grid_switch_current(job, plant_id)

                    m_ok = _re_sm_ok.search(line)
                    if m_ok:
                        pid = m_ok.group(1) or job.grid_current
                        if pid:
                            _grid_set_status(job, str(pid), "ok")
                        continue

                    if _re_sm_fail.search(line):
                        pid = job.grid_current
                        m_plant = _re_sm_plant.search(line)
                        if m_plant:
                            pid = m_plant.group(1)
                        if pid:
                            _grid_set_status(job, str(pid), "fail")
                        continue

                    if _re_sm_no_inv.search(line) and job.grid_current:
                        _grid_set_status(job, job.grid_current, "fail")
                        continue
        finally:
            if sm_conn is not None:
                try:
                    sm_conn.close()
                except Exception:
                    pass
    except Exception:
        return


def _shinemonitor_plants(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Devuelve {plant_id: [table_name,...]} desde meta_devices.

    La operatividad de ShineMonitor es por planta (como el progreso [i/total] en el log).
    """

    out: dict[str, list[str]] = {}
    try:
        rows = conn.execute("SELECT plant_id, table_name FROM meta_devices").fetchall()
        for r in rows:
            if not r or r[0] is None or r[1] is None:
                continue
            pid = str(r[0])
            t = str(r[1])
            if not t:
                continue
            out.setdefault(pid, []).append(t)
    except Exception:
        return {}
    return out


def _sqlite_max_id(conn: sqlite3.Connection, table: str) -> int:
    try:
        row = conn.execute(f'SELECT MAX(id) FROM "{table}"').fetchone()
        v = row[0] if row else 0
        return int(v or 0)
    except Exception:
        return 0


def _sqlite_max_ok_id(conn: sqlite3.Connection, table: str) -> int:
    """MAX(id) contando solo filas OK si existe la columna status.

    Si la tabla no tiene status (o falla la query), vuelve a MAX(id).
    """

    try:
        row = conn.execute(f"SELECT MAX(id) FROM \"{table}\" WHERE status='OK'").fetchone()
        v = row[0] if row else 0
        return int(v or 0)
    except Exception:
        return _sqlite_max_id(conn, table)


def _sqlite_max_ok_voltage_id(conn: sqlite3.Connection, table: str, voltage_col: str) -> int:
    """MAX(id) contando solo filas OK con voltaje no vacío.

    Si la tabla no tiene status/columna o falla la query, vuelve a MAX(id) o a MAX(id) OK.
    """

    try:
        q = (
            f'SELECT id FROM "{table}" '
            f"WHERE status='OK' AND \"{voltage_col}\" IS NOT NULL AND \"{voltage_col}\" != '' "
            "ORDER BY id DESC LIMIT 1"
        )
        row = conn.execute(q).fetchone()
        v = row[0] if row else 0
        return int(v or 0)
    except Exception:
        return _sqlite_max_ok_id(conn, table)


def _values_voltage_col(conn: sqlite3.Connection, table: str) -> str | None:
    """Resuelve la columna real de voltaje en tablas de Values (c_inverter_voltage_* o c_battery_voltage_*)."""
    try:
        rows = conn.execute(
            "SELECT header_text, column_name FROM meta_columns WHERE table_name = ?",
            (table,),
        ).fetchall()
        fallback_bat: str | None = None
        for h_txt, col_nm in rows:
            hl = str(h_txt or "").lower()
            cn = str(col_nm or "").strip()
            if not cn:
                continue
            if "inverter voltage" in hl:
                return cn
            if fallback_bat is None and "battery voltage" in hl:
                fallback_bat = cn
        if fallback_bat:
            return fallback_bat
    except Exception:
        pass
    try:
        cols = _sqlite_columns(conn, table)
        if "Inverter_Voltage_V" in cols:
            return "Inverter_Voltage_V"
        for c in cols:
            cl = c.lower()
            if cl.startswith("c_inverter_voltage"):
                return c
        for c in cols:
            cl = c.lower()
            if cl.startswith("c_battery_voltage"):
                return c
    except Exception:
        pass
    return None


def _snapshot_baseline_max_id(provider: str) -> dict[str, int] | None:
    """Snapshot por corrida: max(id) por tabla esperada.

    Se usa para medir operatividad: si un target inserta filas nuevas, MAX(id) sube.
    """

    db_name = _provider_db_name(provider)
    if not db_name:
        return None
    dbs = {d["name"] for d in _list_sqlite_files()}
    if db_name not in dbs:
        return None

    try:
        conn = _sqlite_open_by_name(db_name)
        with conn:
            tables = _provider_expected_tables(conn, provider)
            if not tables:
                return None

            out: dict[str, int] = {}
            for t in tables:
                try:
                    if provider == "shinemonitor":
                        out[t] = _sqlite_max_ok_voltage_id(conn, t, "Inverter Voltage(V)")
                    elif provider == "values":
                        vcol = _values_voltage_col(conn, t)
                        out[t] = _sqlite_max_ok_voltage_id(conn, t, vcol) if vcol else _sqlite_max_id(conn, t)
                    else:
                        out[t] = _sqlite_max_id(conn, t)
                except Exception:
                    out[t] = 0
            return out
    except Exception:
        return None


def _start_job(provider: str) -> Job:
    if provider not in PROVIDERS:
        raise ValueError("provider inválido")

    _ensure_storage()
    meta = PROVIDERS[provider]

    log_path = STORAGE_DIR / meta["log"]
    # Reiniciar log por corrida
    try:
        log_path.write_text("", encoding="utf-8")
    except Exception:
        pass

    # Reiniciar base offset: para una corrida nueva siempre mostramos desde 0.
    with _jobs_lock:
        _log_base_pos[provider] = 0

    _reload_dotenv_to_environ()
    env = os.environ.copy()
    others_running = _other_running_providers(current=provider)
    # Defaults solo si NO están en el entorno ni en .env (con valor no vacío).
    if not str(env.get("HEADLESS") or "").strip() and not _dotenv_defines("HEADLESS"):
        env["HEADLESS"] = "true"
    if not str(env.get("PYTHONUNBUFFERED") or "").strip() and not _dotenv_defines("PYTHONUNBUFFERED"):
        env["PYTHONUNBUFFERED"] = "1"
    env["WEBUI_MANAGED_JOB"] = "1"

    # Values: por defecto, usar TURBO para evitar el reset pesado por monitor.
    if provider == "values" and not str(env.get("VALUES_TURBO") or "").strip() and not _dotenv_defines("VALUES_TURBO"):
        env["VALUES_TURBO"] = "1"

    # ShineMonitor: timeouts acotados para evitar bloqueos largos por planta.
    if provider == "shinemonitor":
        if not str(env.get("SHINE_DEFAULT_TIMEOUT_MS") or "").strip() and not _dotenv_defines("SHINE_DEFAULT_TIMEOUT_MS"):
            env["SHINE_DEFAULT_TIMEOUT_MS"] = "18000" if others_running else "15000"
        if not str(env.get("SHINE_NAV_TIMEOUT_MS") or "").strip() and not _dotenv_defines("SHINE_NAV_TIMEOUT_MS"):
            env["SHINE_NAV_TIMEOUT_MS"] = "60000" if others_running else "45000"

    # Values: permitir subir timeouts cuando hay concurrencia.
    if provider == "values":
        if not str(env.get("VALUES_DEFAULT_TIMEOUT_MS") or "").strip() and not _dotenv_defines("VALUES_DEFAULT_TIMEOUT_MS"):
            env["VALUES_DEFAULT_TIMEOUT_MS"] = "45000"
        if not str(env.get("VALUES_NAV_TIMEOUT_MS") or "").strip() and not _dotenv_defines("VALUES_NAV_TIMEOUT_MS"):
            env["VALUES_NAV_TIMEOUT_MS"] = "120000"

    # Usar el python del venv si existe, sino el del proceso actual.
    venv_py = BASE_DIR / ".venv" / "Scripts" / "python.exe"
    python_exe = str(venv_py) if venv_py.exists() else sys.executable

    script_path = BASE_DIR / meta["script"]
    if not script_path.exists():
        raise FileNotFoundError(f"No existe {script_path}")

    # Lanzar proceso y volcar salida al log.
    # Usamos -u para stdout sin buffer.
    f = log_path.open("a", encoding="utf-8", buffering=1)
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        keys = [
            "HEADLESS",
            "BROWSER",
            "PLANT_ID",
            "SHINE_DEFAULT_TIMEOUT_MS",
            "SHINE_NAV_TIMEOUT_MS",
            "VALUES_TURBO",
            "VALUES_DEFAULT_TIMEOUT_MS",
            "VALUES_NAV_TIMEOUT_MS",
            "VALUES_USE_DEVICE_LIST",
            "VALUES_LIMIT_MONITORS",
        ]
        f.write(f"[WEBUI] started_at={ts}\n")
        f.write(f"[WEBUI] provider={provider}\n")
        f.write(f"[WEBUI] python={python_exe}\n")
        f.write(f"[WEBUI] script={script_path.name}\n")
        shown = {k: env.get(k) for k in keys if env.get(k) is not None}
        if shown:
            f.write(f"[WEBUI] env={json.dumps(shown, ensure_ascii=False)}\n")
        f.write("[WEBUI] ---\n")
        f.flush()
    except Exception:
        pass

    baseline = _snapshot_baseline_max_id(provider)
    proc = subprocess.Popen(
        [python_exe, "-u", str(script_path)],
        cwd=str(BASE_DIR),
        env=env,
        stdout=f,
        stderr=subprocess.STDOUT,
        text=True,
    )
    job = Job(
        provider=provider,
        started_at=time.time(),
        log_path=log_path,
        baseline_max_id=baseline,
        pid=proc.pid,
        running=True,
    )

    # Inicializar targets del grid lo antes posible para que se vean celdas grises
    # incluso si SQLite todavía no está disponible.
    try:
        job.grid_targets = _grid_targets_from_storage(provider)
        for t in job.grid_targets:
            job.grid_status.setdefault(t, "pending")
    except Exception:
        pass

    def _waiter() -> None:
        code = proc.wait()
        try:
            f.flush()
        except Exception:
            pass
        try:
            f.close()
        except Exception:
            pass
        with _jobs_lock:
            j = _jobs.get(provider)
            if j:
                j.exit_code = code
                j.running = False
                j.ended_at = time.time()
        with _jobs_lock:
            _procs.pop(provider, None)

        # Consolidar WAL al final para que el archivo .sqlite refleje datos/schema.
        try:
            db_name = _provider_db_name(provider)
            if db_name:
                _sqlite_checkpoint(db_name)
        except Exception:
            pass

        # Guardar último status grid y eventos de tendencia.
        try:
            _finalize_run(provider, job)
        except Exception:
            pass

    with _jobs_lock:
        _jobs[provider] = job
        _procs[provider] = proc

    threading.Thread(target=_waiter, daemon=True).start()
    return job


def _job_status(provider: str) -> dict[str, Any]:
    with _jobs_lock:
        j = _jobs.get(provider)
        p = _procs.get(provider)
    if not j:
        return {
            "provider": provider,
            "label": PROVIDERS.get(provider, {}).get("label", provider),
            "running": False,
            "started_at": None,
            "pid": None,
            "exit_code": None,
            "log": str((STORAGE_DIR / PROVIDERS.get(provider, {}).get("log", "")).name),
        }
    if p and j.running:
        code = p.poll()
        if code is not None:
            j.exit_code = code
            j.running = False
            with _jobs_lock:
                _procs.pop(provider, None)

    elapsed = None
    if j.started_at:
        end_ts = j.ended_at or (time.time() if j.running else None)
        if end_ts:
            elapsed = max(0, round(end_ts - j.started_at, 1))

    return {
        "provider": provider,
        "label": PROVIDERS[provider]["label"],
        "running": bool(j.running),
        "started_at": j.started_at,
        "ended_at": j.ended_at,
        "elapsed_seconds": elapsed,
        "pid": j.pid,
        "exit_code": j.exit_code,
        "log": j.log_path.name,
        "stop_requested": bool(j.stop_requested),
        "stop_requested_at": j.stop_requested_at,
    }


def _stop_job(provider: str) -> dict[str, Any]:
    with _jobs_lock:
        proc = _procs.get(provider)
        job = _jobs.get(provider)

    if not proc or not job or not job.running:
        return {"ok": False, "error": "no está ejecutándose", "status": _job_status(provider)}

    try:
        with _jobs_lock:
            j = _jobs.get(provider)
            if j:
                j.stop_requested = True
                j.stop_requested_at = time.time()

        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    except Exception as e:
        return {"ok": False, "error": f"no se pudo detener: {type(e).__name__}: {e}", "status": _job_status(provider)}

    with _jobs_lock:
        _procs.pop(provider, None)
        job.running = False
        # exit_code puede quedar None si se kill; lo dejamos así.

    return {"ok": True, "status": _job_status(provider)}


def _read_log(provider: str, pos: int) -> dict[str, Any]:
    meta = PROVIDERS.get(provider)
    if not meta:
        return {"text": "", "pos": pos}

    path = STORAGE_DIR / meta["log"]
    if not path.exists():
        return {"text": "", "pos": pos}

    with _jobs_lock:
        base_pos = int(_log_base_pos.get(provider, 0) or 0)

    if pos < base_pos:
        pos = base_pos

    with path.open("rb") as f:
        try:
            f.seek(max(0, pos))
        except Exception:
            f.seek(0)
        data = f.read(64 * 1024)
        new_pos = f.tell()

    text = data.decode("utf-8", errors="replace")
    return {"text": text, "pos": new_pos}


def _clear_log(provider: str) -> dict[str, Any]:
    """Marca el log como 'limpiado' sin truncar el archivo.

    En Windows, truncar el archivo mientras el proceso lo está escribiendo puede fallar.
    Usamos un offset base: los reads empiezan desde el tamaño actual del archivo.
    """

    meta = PROVIDERS.get(provider)
    if not meta:
        return {"ok": False, "error": "provider inválido"}

    path = STORAGE_DIR / meta["log"]
    try:
        size = path.stat().st_size if path.exists() else 0
    except Exception:
        size = 0

    with _jobs_lock:
        _log_base_pos[provider] = int(size)

    grid_path = _last_status_grid_file(provider)
    if grid_path.exists():
        try:
            grid_path.unlink()
        except Exception:
            pass

    return {"ok": True, "provider": provider, "base_pos": int(size)}


def _list_sqlite_files() -> list[dict[str, Any]]:
    """Lista DBs sqlite en la raíz, storage o carpeta deploy."""
    items: list[dict[str, Any]] = []
    seen = set()
    for d in (STORAGE_DIR, BASE_DIR, BASE_DIR / "Captura_Inversores_Deploy"):
        if not d.exists():
            continue
        for p in sorted(d.glob("*.sqlite"), key=lambda x: x.name.lower()):
            if p.name in seen:
                continue
            seen.add(p.name)
            try:
                st = p.stat()
                items.append({
                    "name": p.name,
                    "size": int(st.st_size),
                    "mtime": float(st.st_mtime),
                })
            except Exception:
                items.append({"name": p.name, "size": None, "mtime": None})
    return items


def _sqlite_open_by_name(db_name: str) -> sqlite3.Connection:
    allowed = {d["name"] for d in _list_sqlite_files()}
    if db_name not in allowed:
        raise ValueError("db inválida")

    path = BASE_DIR / db_name
    if not path.exists() or path.stat().st_size == 0:
        for cand in (BASE_DIR / "Captura_Inversores_Deploy" / db_name, STORAGE_DIR / db_name):
            if cand.exists() and cand.stat().st_size > 0:
                path = cand
                break
    if not path.exists():
        raise FileNotFoundError("db no existe")

    # Abrir en modo solo-lectura para no interferir con el proceso writer.
    # Usamos URI porque maneja espacios y permite mode=ro.
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(
        uri,
        uri=True,
        timeout=15.0,
        check_same_thread=False,
        isolation_level=None,  # autocommit: evita transacciones largas de lectura
    )
    try:
        conn.execute("PRAGMA query_only=ON")
    except Exception:
        pass
    try:
        conn.execute("PRAGMA busy_timeout=15000")
    except Exception:
        pass
    try:
        conn.execute("PRAGMA read_uncommitted=1")
    except Exception:
        pass
    return conn


def _sqlite_open_rw_by_name(db_name: str) -> sqlite3.Connection:
    """Abre la DB en modo lectura-escritura para operaciones de escritura (DROP TABLE, etc.)."""

    allowed = {d["name"] for d in _list_sqlite_files()}
    if db_name not in allowed:
        raise ValueError("db inválida")

    path = BASE_DIR / db_name
    if not path.exists() or path.stat().st_size == 0:
        for cand in (BASE_DIR / "Captura_Inversores_Deploy" / db_name, STORAGE_DIR / db_name):
            if cand.exists() and cand.stat().st_size > 0:
                path = cand
                break
    if not path.exists():
        raise FileNotFoundError("db no existe")

    conn = sqlite3.connect(
        str(path),
        timeout=30.0,
        check_same_thread=False,
    )
    try:
        conn.execute("PRAGMA busy_timeout=30000")
    except Exception:
        pass
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        pass
    return conn


def _sqlite_checkpoint(db_name: str) -> None:
    """Fuerza checkpoint de WAL para que datos/schema se escriban en el .sqlite.

    Esto evita casos donde el .sqlite queda en 4KB y todo está en -wal, lo cual
    puede verse como "sin tablas" en algunos visores.
    """

    path = BASE_DIR / db_name
    if not path.exists() or path.stat().st_size == 0:
        return

    # Intentar varias veces por si hay un lector momentáneo.
    for _ in range(5):
        try:
            conn = sqlite3.connect(str(path), timeout=1.5, check_same_thread=False, isolation_level=None)
            try:
                row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                # Formato esperado: (busy, log, checkpointed)
                busy = int(row[0]) if row and row[0] is not None else 0
                if busy == 0:
                    return
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception:
            pass
        time.sleep(0.2)
    return


def _sqlite_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    return [str(r[0]) for r in rows]


def _sqlite_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return [str(r[1]) for r in rows]


def _sqlite_rows(
    conn: sqlite3.Connection,
    *,
    table: str,
    limit: int,
    offset: int,
    order_by: str | None,
    desc: bool,
) -> dict[str, Any]:
    tables = set(_sqlite_tables(conn))
    if table not in tables:
        raise ValueError("tabla inválida")

    cols = _sqlite_columns(conn, table)
    if not cols:
        return {"columns": [], "rows": [], "limit": limit, "offset": offset}

    order_sql = ""
    if order_by:
        if order_by not in cols:
            raise ValueError("order_by inválido")
        order_sql = f' ORDER BY "{order_by}" ' + ("DESC" if desc else "ASC")

    q = f'SELECT * FROM "{table}"{order_sql} LIMIT ? OFFSET ?'
    rows = conn.execute(q, (int(limit), int(offset))).fetchall()
    out_rows = [list(r) for r in rows]
    return {"columns": cols, "rows": out_rows, "limit": int(limit), "offset": int(offset)}


_FLOAT_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _parse_float(value: Any) -> float | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    m = _FLOAT_RE.search(s.replace(",", "."))
    if not m:
        return None
    try:
        return float(m.group(0))
    except Exception:
        return None


def _parse_epoch(value: Any) -> float | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None

    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return float(dt.timestamp())
    except Exception:
        pass

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(s, fmt)
            return float(dt.timestamp())
        except Exception:
            continue
    return None


def _metrics() -> dict[str, Any]:
    """Calcula métricas desde las DB SQLite si existen."""

    dbs = {d["name"] for d in _list_sqlite_files()}

    providers: dict[str, Any] = {
        "growatt": {
            "device_count": 0,
            "current_voltage": None,
            "sparkline": [],
            "operativity_pct": None,
            "operativity_ok": 0,
            "operativity_total": 0,
            "operativity_started_at": None,
        },
        "shinemonitor": {
            "device_count": 0,
            "current_voltage": None,
            "sparkline": [],
            "operativity_pct": None,
            "operativity_ok": 0,
            "operativity_total": 0,
            "operativity_started_at": None,
        },
        "values": {
            "device_count": 0,
            "current_voltage": None,
            "sparkline": [],
            "operativity_pct": None,
            "operativity_ok": 0,
            "operativity_total": 0,
            "operativity_started_at": None,
        },
    }

    all_latest: list[float] = []

    # Growatt
    if "Voltage Growatt.sqlite" in dbs:
        try:
            conn = _sqlite_open_by_name("Voltage Growatt.sqlite")
            try:
                all_g_tables = [t for t in _sqlite_tables(conn) if t.startswith("g_")]
                # Filtrar tablas activas contra growatt-dashboard.json si existe para no inflar el divisor con tablas huérfanas antiguas
                active_g_tables = list(all_g_tables)
                dash_ok_count = 0
                dash_total_count = 0
                try:
                    dash_p = STORAGE_DIR / "growatt-dashboard.json"
                    if dash_p.exists():
                        dash_obj = json.loads(dash_p.read_text(encoding="utf-8", errors="ignore") or "{}")
                        dash_plants = dash_obj.get("plants") or []
                        dash_res = dash_obj.get("results") or []
                        if isinstance(dash_plants, list) and dash_plants:
                            dash_total_count = len(dash_plants)
                        if isinstance(dash_res, list) and dash_res:
                            ok_idx = {r.get("index") for r in dash_res if isinstance(r, dict) and r.get("index") is not None}
                            dash_ok_count = len(ok_idx)
                            from providers.growatt.voltage_sqlite import monitor_table_name
                            expected_names = set()
                            for r in dash_res:
                                if isinstance(r, dict):
                                    p_nm = str(r.get("plant_name") or "").strip()
                                    d_sr = str(r.get("device_serial") or "").strip()
                                    if p_nm:
                                        expected_names.add(monitor_table_name(f"{p_nm}__{d_sr}" if d_sr else p_nm))
                                        expected_names.add(monitor_table_name(p_nm))
                            matched = [t for t in all_g_tables if t in expected_names]
                            if matched:
                                active_g_tables = matched
                except Exception:
                    pass

                tables = active_g_tables
                providers["growatt"]["device_count"] = dash_total_count or len(tables)

                started_at = _job_status("growatt").get("started_at")
                providers["growatt"]["operativity_started_at"] = started_at
                with _jobs_lock:
                    j = _jobs.get("growatt")
                    baseline = j.baseline_max_id if j else None

                if dash_total_count > 0 and dash_ok_count > 0:
                    providers["growatt"]["operativity_ok"] = dash_ok_count
                    providers["growatt"]["operativity_total"] = dash_total_count
                    providers["growatt"]["operativity_pct"] = int(round((dash_ok_count / dash_total_count) * 100))
                elif baseline is not None and tables:
                    ok = 0
                    total = len(tables)
                    for t in tables:
                        base_id = int((baseline.get(t) if isinstance(baseline, dict) else 0) or 0)
                        cur_id = _sqlite_max_id(conn, t)
                        if cur_id > base_id:
                            ok += 1
                    providers["growatt"]["operativity_ok"] = ok
                    providers["growatt"]["operativity_total"] = total
                    providers["growatt"]["operativity_pct"] = int(round((ok / total) * 100)) if total else None
                elif started_at and tables:
                    # Fallback (antiguo): por timestamp.
                    ok = 0
                    total = len(tables)
                    for t in tables:
                        try:
                            cols = set(_sqlite_columns(conn, t))
                            if "update_time" not in cols:
                                continue
                            row = conn.execute(
                                f'SELECT "update_time" FROM "{t}" ORDER BY id DESC LIMIT 1'
                            ).fetchone()
                            ts = _parse_epoch(row[0] if row else None)
                            if ts is not None and ts >= float(started_at):
                                ok += 1
                        except Exception:
                            continue
                    providers["growatt"]["operativity_ok"] = ok
                    providers["growatt"]["operativity_total"] = total
                    providers["growatt"]["operativity_pct"] = int(round((ok / total) * 100)) if total else None

                latest_vals: list[float] = []
                for t in tables:
                    try:
                        row = conn.execute(
                            f'SELECT "ac_output_voltage_frequency" FROM "{t}" ORDER BY id DESC LIMIT 1'
                        ).fetchone()
                        v = _parse_float(row[0] if row else None)
                        if v is not None:
                            latest_vals.append(v)
                    except Exception:
                        continue
                if latest_vals:
                    cur = sum(latest_vals) / len(latest_vals)
                    providers["growatt"]["current_voltage"] = cur
                    all_latest.extend(latest_vals)

                # Sparkline: usar primer monitor como referencia
                if tables:
                    t0 = tables[0]
                    try:
                        rows = conn.execute(
                            f'SELECT "ac_output_voltage_frequency" FROM "{t0}" ORDER BY id DESC LIMIT 30'
                        ).fetchall()
                        series = []
                        for r in reversed(rows):
                            vv = _parse_float(r[0])
                            if vv is not None:
                                series.append(vv)
                        providers["growatt"]["sparkline"] = series
                    except Exception:
                        pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception:
            pass

    # ShineMonitor
    if "Voltage  Shinemonitor.sqlite" in dbs:
        try:
            conn = _sqlite_open_by_name("Voltage  Shinemonitor.sqlite")
            try:
                try:
                    rows = conn.execute("SELECT table_name FROM meta_devices ORDER BY table_name").fetchall()
                    tables = [str(r[0]) for r in rows if r and r[0]]
                except Exception:
                    tables = []
                providers["shinemonitor"]["device_count"] = len(tables)

                st_sm = _job_status("shinemonitor")
                started_at = st_sm.get("started_at")
                providers["shinemonitor"]["operativity_started_at"] = started_at
                with _jobs_lock:
                    j = _jobs.get("shinemonitor")
                    baseline = j.baseline_max_id if j else None

                plants = _shinemonitor_plants(conn) if tables else {}

                # Por requerimiento: operatividad solo al final (no mientras corre).
                if (not st_sm.get("running")) and baseline is not None and tables:
                    if plants:
                        ok = 0
                        total = len(plants)
                        for _, ptables in plants.items():
                            plant_ok = False
                            for t in ptables:
                                base_id = int((baseline.get(t) if isinstance(baseline, dict) else 0) or 0)
                                cur_id = _sqlite_max_ok_voltage_id(conn, t, "Inverter Voltage(V)")
                                if cur_id > base_id:
                                    plant_ok = True
                                    break
                            if plant_ok:
                                ok += 1
                        providers["shinemonitor"]["operativity_ok"] = ok
                        providers["shinemonitor"]["operativity_total"] = total
                        providers["shinemonitor"]["operativity_pct"] = int(round((ok / total) * 100)) if total else None
                    else:
                        ok = 0
                        total = len(tables)
                        for t in tables:
                            base_id = int((baseline.get(t) if isinstance(baseline, dict) else 0) or 0)
                            cur_id = _sqlite_max_ok_voltage_id(conn, t, "Inverter Voltage(V)")
                            if cur_id > base_id:
                                ok += 1
                        providers["shinemonitor"]["operativity_ok"] = ok
                        providers["shinemonitor"]["operativity_total"] = total
                        providers["shinemonitor"]["operativity_pct"] = int(round((ok / total) * 100)) if total else None
                elif (not st_sm.get("running")) and started_at and tables:
                    try:
                        started = float(started_at)
                    except Exception:
                        started = None

                    if started is not None:
                        if plants:
                            ok = 0
                            total = len(plants)
                            for _, ptables in plants.items():
                                plant_ok = False
                                for t in ptables:
                                    try:
                                        cols = set(_sqlite_columns(conn, t))
                                        if "captured_at" not in cols:
                                            continue
                                        q = (
                                            f'SELECT "captured_at" FROM "{t}" '
                                            "WHERE status='OK' AND \"Inverter Voltage(V)\" IS NOT NULL AND \"Inverter Voltage(V)\" != '' "
                                            "ORDER BY captured_at DESC, id DESC LIMIT 1"
                                        )
                                        row = conn.execute(q).fetchone()
                                        ts = _parse_epoch(row[0] if row else None)
                                        if ts is not None and ts >= started:
                                            plant_ok = True
                                            break
                                    except Exception:
                                        continue
                                if plant_ok:
                                    ok += 1
                            providers["shinemonitor"]["operativity_ok"] = ok
                            providers["shinemonitor"]["operativity_total"] = total
                            providers["shinemonitor"]["operativity_pct"] = int(round((ok / total) * 100)) if total else None
                        else:
                            ok = 0
                            total = len(tables)
                            for t in tables:
                                try:
                                    cols = set(_sqlite_columns(conn, t))
                                    if "captured_at" not in cols:
                                        continue
                                    q = (
                                        f'SELECT "captured_at" FROM "{t}" '
                                        "WHERE status='OK' AND \"Inverter Voltage(V)\" IS NOT NULL AND \"Inverter Voltage(V)\" != '' "
                                        "ORDER BY captured_at DESC, id DESC LIMIT 1"
                                    )
                                    row = conn.execute(q).fetchone()
                                    ts = _parse_epoch(row[0] if row else None)
                                    if ts is not None and ts >= started:
                                        ok += 1
                                except Exception:
                                    continue
                            providers["shinemonitor"]["operativity_ok"] = ok
                            providers["shinemonitor"]["operativity_total"] = total
                            providers["shinemonitor"]["operativity_pct"] = int(round((ok / total) * 100)) if total else None

                latest_vals: list[float] = []
                for t in tables:
                    try:
                        row = conn.execute(
                            f'SELECT "Inverter Voltage(V)" FROM "{t}" '
                            "WHERE status='OK' AND \"Inverter Voltage(V)\" != '' "
                            "ORDER BY captured_at DESC, id DESC LIMIT 1"
                        ).fetchone()
                        v = _parse_float(row[0] if row else None)
                        if v is not None:
                            latest_vals.append(v)
                    except Exception:
                        continue
                if latest_vals:
                    cur = sum(latest_vals) / len(latest_vals)
                    providers["shinemonitor"]["current_voltage"] = cur
                    all_latest.extend(latest_vals)

                if tables:
                    t0 = tables[0]
                    try:
                        rows = conn.execute(
                            f'SELECT "Inverter Voltage(V)" FROM "{t0}" '
                            "WHERE \"Inverter Voltage(V)\" != '' "
                            "ORDER BY captured_at DESC, id DESC LIMIT 30"
                        ).fetchall()
                        series = []
                        for r in reversed(rows):
                            vv = _parse_float(r[0])
                            if vv is not None:
                                series.append(vv)
                        providers["shinemonitor"]["sparkline"] = series
                    except Exception:
                        pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception:
            pass

    # Values
    if "Voltage  Values.sqlite" in dbs:
        try:
            conn = _sqlite_open_by_name("Voltage  Values.sqlite")
            try:
                try:
                    rows = conn.execute("SELECT table_name FROM meta_monitors ORDER BY table_name").fetchall()
                    tables = [str(r[0]) for r in rows if r and r[0]]
                except Exception:
                    tables = []
                providers["values"]["device_count"] = len(tables)

                started_at = _job_status("values").get("started_at")
                providers["values"]["operativity_started_at"] = started_at
                with _jobs_lock:
                    j = _jobs.get("values")
                    baseline = j.baseline_max_id if j else None

                if baseline is not None and tables:
                    ok = 0
                    total = len(tables)
                    for t in tables:
                        base_id = int((baseline.get(t) if isinstance(baseline, dict) else 0) or 0)
                        cur_id = _sqlite_max_ok_id(conn, t)
                        if cur_id > base_id:
                            ok += 1
                    providers["values"]["operativity_ok"] = ok
                    providers["values"]["operativity_total"] = total
                    providers["values"]["operativity_pct"] = int(round((ok / total) * 100)) if total else None
                elif started_at and tables:
                    ok = 0
                    total = len(tables)
                    for t in tables:
                        try:
                            cols = set(_sqlite_columns(conn, t))
                            if "captured_at" not in cols:
                                continue
                            row = conn.execute(
                                f'SELECT "captured_at" FROM "{t}" ORDER BY captured_at DESC, id DESC LIMIT 1'
                            ).fetchone()
                            ts = _parse_epoch(row[0] if row else None)
                            if ts is not None and ts >= float(started_at):
                                ok += 1
                        except Exception:
                            continue
                    providers["values"]["operativity_ok"] = ok
                    providers["values"]["operativity_total"] = total
                    providers["values"]["operativity_pct"] = int(round((ok / total) * 100)) if total else None

                latest_vals: list[float] = []
                first_vcol: str | None = None
                for t in tables:
                    try:
                        use_col = _values_voltage_col(conn, t)
                        if not use_col:
                            continue
                        if first_vcol is None:
                            first_vcol = use_col
                        row = conn.execute(
                            f'SELECT "{use_col}" FROM "{t}" '
                            f'WHERE "{use_col}" IS NOT NULL AND "{use_col}" != \'\' '
                            "ORDER BY captured_at DESC, id DESC LIMIT 1"
                        ).fetchone()
                        v = _parse_float(row[0] if row else None)
                        if v is not None:
                            latest_vals.append(v)
                    except Exception:
                        continue
                if latest_vals:
                    cur = sum(latest_vals) / len(latest_vals)
                    providers["values"]["current_voltage"] = cur
                    all_latest.extend(latest_vals)

                if tables:
                    t0 = tables[0]
                    try:
                        col0 = _values_voltage_col(conn, t0) or first_vcol
                        if col0:
                            rows = conn.execute(
                                f'SELECT "{col0}" FROM "{t0}" ORDER BY captured_at DESC, id DESC LIMIT 30'
                            ).fetchall()
                            series = []
                            for r in reversed(rows):
                                vv = _parse_float(r[0])
                                if vv is not None:
                                    series.append(vv)
                            providers["values"]["sparkline"] = series
                    except Exception:
                        pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception:
            pass

    avg = (sum(all_latest) / len(all_latest)) if all_latest else None
    total_devices = int(
        (providers["growatt"].get("device_count") or 0)
        + (providers["shinemonitor"].get("device_count") or 0)
        + (providers["values"].get("device_count") or 0)
    )

    return {
        "total_devices": total_devices,
        "avg_voltage": avg,
        "providers": providers,
        "sqlite_files": sorted(list(dbs)),
        "captured_at": time.time(),
    }


def _last_status_grid_file(provider: str) -> Path:
    return STORAGE_DIR / f"last-status-grid-{provider}.json"


def _save_last_status_grid(provider: str, payload: dict[str, Any]) -> None:
    try:
        _ensure_storage()
        # Escritura atómica: evita JSON truncado si se lee mientras se escribe.
        path = _last_status_grid_file(provider)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        return


def _load_last_status_grid(provider: str) -> dict[str, Any] | None:
    try:
        path = _last_status_grid_file(provider)
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore") or "{}")
        if not isinstance(data, dict):
            return None
        return data
    except Exception:
        return None


def _normalize_cached_grid(
    *,
    provider: str,
    targets: list[str],
    cached: dict[str, Any] | None,
    running: bool,
) -> dict[str, Any]:
    """Alinea el grid guardado con los targets detectados actualmente.

    Evita padding fijo (p.ej. 77) y muestra solo plantas/monitores reales.
    """

    status_map: dict[str, str] = {}
    if cached and isinstance(cached.get("plants"), list):
        for it in cached.get("plants") or []:
            try:
                pid = str(it.get("plant_id") or "").strip()
                st = str(it.get("status") or "").strip() or "pending"
                if pid:
                    status_map[pid] = st
            except Exception:
                continue

    if provider == "growatt" and (not status_map or not any(v == "ok" for v in status_map.values())):
        try:
            dash_path = STORAGE_DIR / "growatt-dashboard.json"
            if dash_path.exists():
                dash_data = json.loads(dash_path.read_text(encoding="utf-8", errors="ignore") or "{}")
                dash_results = dash_data.get("results") or []
                if isinstance(dash_results, list) and dash_results:
                    ok_indices = {str(int(r.get("index")) + 1) for r in dash_results if isinstance(r, dict) and r.get("index") is not None}
                    for t in targets:
                        status_map[t] = "ok" if t in ok_indices else "fail"
        except Exception:
            pass

    name_map = _grid_target_names_from_storage(provider)
    items = [
        {"plant_id": t, "name": (name_map.get(t) or ""), "status": status_map.get(t, "pending")}
        for t in targets
    ]
    ok = sum(1 for p in items if p["status"] == "ok")
    fail = sum(1 for p in items if p["status"] == "fail")
    retry = sum(1 for p in items if p["status"] == "retry")
    pending = sum(1 for p in items if p["status"] == "pending")
    return {
        "provider": provider,
        "running": bool(running),
        "plants": items,
        "ok": int(ok),
        "fail": int(fail),
        "retry": int(retry),
        "pending": int(pending),
        "total": int(len(items)),
        "updated_at": time.time(),
    }


def _status_grid(provider: str) -> dict[str, Any]:
    st = _job_status(provider)
    with _jobs_lock:
        job = _jobs.get(provider)
        baseline = job.baseline_max_id if job else None

    cached = _load_last_status_grid(provider)

    # Targets preferidos (para pintar grilla aunque no exista SQLite).
    # IMPORTANTE: al terminar una corrida, el scraper puede estar escribiendo el
    # snapshot (storage/*.json). Si ese JSON queda momentáneamente inválido,
    # _grid_targets_from_storage devuelve [] y la grilla caería a SQLite (menos celdas).
    # Por eso usamos fallback a job.grid_targets (si existe) y luego al cache.
    targets = _grid_targets_from_storage(provider)
    if (not targets) and job and job.grid_targets:
        targets = list(job.grid_targets)
    if (not targets) and cached and isinstance(cached.get("plants"), list):
        from_cache: list[str] = []
        for it in cached.get("plants") or []:
            try:
                pid = str((it or {}).get("plant_id") or "").strip()
            except Exception:
                pid = ""
            if pid:
                from_cache.append(pid)
        if from_cache:
            targets = from_cache

    name_map = _grid_target_names_from_storage(provider)
    if (not name_map) and cached and isinstance(cached.get("plants"), list):
        for it in cached.get("plants") or []:
            try:
                pid = str((it or {}).get("plant_id") or "").strip()
                nm = str((it or {}).get("name") or "").strip()
            except Exception:
                pid, nm = "", ""
            if pid and nm:
                name_map[pid] = nm

    # En ejecución: actualizar en vivo desde el log.
    if st.get("running") and job:
        if not job.grid_targets and targets:
            job.grid_targets = targets
            for t in targets:
                job.grid_status.setdefault(t, "pending")
        _update_job_live_grid(provider, job)
        tlist = job.grid_targets or targets
        items = [
            {"plant_id": t, "name": (name_map.get(t) or ""), "status": (job.grid_status.get(t) or "pending")}
            for t in (tlist or [])
        ]
        ok = sum(1 for p in items if p["status"] == "ok")
        fail = sum(1 for p in items if p["status"] == "fail")
        retry = sum(1 for p in items if p["status"] == "retry")
        pending = sum(1 for p in items if p["status"] == "pending")
        return {
            "provider": provider,
            "running": True,
            "plants": items,
            "ok": int(ok),
            "fail": int(fail),
            "retry": int(retry),
            "pending": int(pending),
            "total": int(len(items)),
            "updated_at": time.time(),
        }

    # No está corriendo:
    # - Growatt/Values: mostramos el último grid guardado (derivado del log) y lo normalizamos.
    # - ShineMonitor: intentamos recalcular desde SQLite usando baseline; si no se puede, caemos al cache.
    if provider in ("growatt", "values"):
        if targets:
            return _normalize_cached_grid(provider=provider, targets=targets, cached=cached, running=False)
        return cached if cached else {
            "provider": provider,
            "running": False,
            "plants": [],
            "ok": 0,
            "fail": 0,
            "retry": 0,
            "pending": 0,
            "total": 0,
            "updated_at": time.time(),
        }

    db_name = _provider_db_name(provider)
    dbs = {d["name"] for d in _list_sqlite_files()}
    if not db_name or db_name not in dbs:
        return cached if cached else {
            "provider": provider,
            "running": False,
            "plants": [],
            "ok": 0,
            "fail": 0,
            "retry": 0,
            "pending": 0,
            "total": 0,
            "updated_at": time.time(),
        }

    statuses: dict[str, str] = {}
    items: list[dict[str, Any]] = []

    # ShineMonitor: si el servidor reinició y no hay baseline, aun así podemos
    # mostrar un estado consistente leyendo la última fila real en SQLite.

    # Si no hay targets desde storage, caer a targets desde SQLite.
    if not targets:
        try:
            conn = _sqlite_open_by_name(db_name)
            try:
                if provider == "shinemonitor":
                    targets = sorted(
                        _shinemonitor_plants(conn).keys(),
                        key=lambda s: int(s) if str(s).isdigit() else str(s),
                    )
                else:
                    targets = _provider_expected_tables(conn, provider)
            finally:
                conn.close()
        except Exception:
            targets = []

    if provider == "shinemonitor":
        # Targets por planta
        plants_map: dict[str, list[str]] = {}
        try:
            conn = _sqlite_open_by_name(db_name)
            try:
                plants_map = _shinemonitor_plants(conn)
            finally:
                conn.close()
        except Exception:
            plants_map = {}

        # IMPORTANTE: el conteo/orden de la grilla debe reflejar lo que se está procesando
        # (snapshot en storage). meta_devices puede no incluir plantas sin tablas (NO_INVERTER/NO_DEVICES).
        plant_ids = list(targets) if targets else sorted(
            plants_map.keys(), key=lambda s: int(s) if str(s).isdigit() else str(s)
        )
        for pid in plant_ids:
            statuses[pid] = "pending"

        # Fail incremental durante ejecución; al finalizar, parseo completo.
        if job and st.get("running"):
            for pid in _parse_shinemonitor_fail_plants_incremental(job):
                statuses[pid] = "fail"
        if job and (not st.get("running")):
            for pid in _parse_shinemonitor_fail_plants_full(job.log_path):
                statuses[pid] = "fail"

        # Caso 1: hay baseline => operatividad por inserciones OK desde baseline.
        if baseline is not None and plants_map:
            try:
                conn = _sqlite_open_by_name(db_name)
                try:
                    for pid in plant_ids:
                        if statuses.get(pid) == "fail":
                            continue
                        tables = plants_map.get(pid) or []
                        if not tables:
                            # Sin tablas (no hubo devices) => decidir por el último evento si existe.
                            ev = _shinemonitor_latest_event_status(conn=conn, plant_id=pid)
                            if ev and ev != "OK":
                                statuses[pid] = "fail"
                            elif not st.get("running"):
                                statuses[pid] = "fail"
                            continue
                        plant_ok = False
                        for t in tables:
                            base_id = int((baseline.get(t) if isinstance(baseline, dict) else 0) or 0)
                            cur_id = _sqlite_max_ok_voltage_id(conn, t, "Inverter Voltage(V)")
                            if cur_id > base_id:
                                plant_ok = True
                                break
                        if plant_ok:
                            statuses[pid] = "ok"
                        elif not st.get("running"):
                            statuses[pid] = "fail"

                finally:
                    conn.close()
            except Exception:
                pass

        # Caso 2: sin baseline (reinicio del servidor, o status histórico):
        # derivar status desde la última fila real de cada device en SQLite.
        if baseline is None and (not st.get("running")):
            try:
                conn = _sqlite_open_by_name(db_name)
                try:
                    for pid in plant_ids:
                        tables = plants_map.get(pid) or []
                        if tables:
                            statuses[pid] = _shinemonitor_plant_status_from_db(
                                conn=conn,
                                plant_id=pid,
                                plants_map=plants_map,
                            )
                        else:
                            # Sin tablas: usar último evento si existe, si no pending.
                            ev = _shinemonitor_latest_event_status(conn=conn, plant_id=pid)
                            if ev and ev != "OK":
                                statuses[pid] = "fail"
                finally:
                    conn.close()
            except Exception:
                pass

        items = [
            {"plant_id": pid, "name": (name_map.get(pid) or ""), "status": statuses.get(pid, "pending")}
            for pid in plant_ids
        ]
    else:
        # Targets por monitor/tabla
        tables: list[str] = []
        try:
            conn = _sqlite_open_by_name(db_name)
            try:
                tables = _provider_expected_tables(conn, provider)
            finally:
                conn.close()
        except Exception:
            tables = []

        tables = [t for t in tables if t]
        for t in tables:
            statuses[t] = "pending"

        if baseline is not None and tables:
            try:
                conn = _sqlite_open_by_name(db_name)
                try:
                    for t in tables:
                        base_id = int((baseline.get(t) if isinstance(baseline, dict) else 0) or 0)
                        if provider == "values":
                            vcol = _values_voltage_col(conn, t)
                            cur_id = _sqlite_max_ok_voltage_id(conn, t, vcol) if vcol else _sqlite_max_id(conn, t)
                        else:
                            cur_id = _sqlite_max_id(conn, t)
                        statuses[t] = "ok" if cur_id > base_id else ("pending" if st.get("running") else "fail")
                finally:
                    conn.close()
            except Exception:
                pass

        items = [{"plant_id": t, "name": (name_map.get(t) or ""), "status": statuses.get(t, "pending")} for t in tables]

    ok = sum(1 for p in items if p["status"] == "ok")
    fail = sum(1 for p in items if p["status"] == "fail")
    retry = sum(1 for p in items if p["status"] == "retry")
    pending = sum(1 for p in items if p["status"] == "pending")
    payload = {
        "provider": provider,
        "running": bool(st.get("running")),
        "plants": items,
        "ok": int(ok),
        "fail": int(fail),
        "retry": int(retry),
        "pending": int(pending),
        "total": int(len(items)),
        "updated_at": time.time(),
    }
    if not st.get("running"):
        _save_last_status_grid(provider, payload)
    return payload


def _finalize_run(provider: str, job: Job) -> None:
    """Al terminar una corrida, calcula el grid final y guarda eventos una sola vez."""

    try:
        # Para Growatt/Values: el grid final se basa en inserciones (log) y reintentos.
        if provider in ("growatt", "values"):
            # Asegurar que el parseo alcanzó el final del archivo.
            _update_job_live_grid(provider, job)
            targets = job.grid_targets or _grid_targets_from_storage(provider)
            # Cerrar último target si quedó en retry.
            if job.grid_current and (job.grid_status.get(job.grid_current) == "retry"):
                job.grid_status[job.grid_current] = "fail"
            if provider == "growatt":
                try:
                    dash_path = STORAGE_DIR / "growatt-dashboard.json"
                    if dash_path.exists():
                        dash_data = json.loads(dash_path.read_text(encoding="utf-8", errors="ignore") or "{}")
                        dash_results = dash_data.get("results") or []
                        for r in dash_results:
                            if isinstance(r, dict) and r.get("index") is not None:
                                job.grid_status[str(int(r.get("index")) + 1)] = "ok"
                except Exception:
                    pass
            # Convertir solo pending/retry a fail en cierre (preservando OK).
            for t in targets:
                stt = (job.grid_status.get(t) or "pending").strip()
                if stt in ("pending", "retry"):
                    job.grid_status[t] = "fail"
            items = [{"plant_id": t, "status": (job.grid_status.get(t) or "fail")} for t in targets]
            ok = sum(1 for p in items if p["status"] == "ok")
            fail = sum(1 for p in items if p["status"] == "fail")
            retry = sum(1 for p in items if p["status"] == "retry")
            pending = sum(1 for p in items if p["status"] == "pending")
            grid = {
                "provider": provider,
                "running": False,
                "plants": items,
                "ok": int(ok),
                "fail": int(fail),
                "retry": int(retry),
                "pending": int(pending),
                "total": int(len(items)),
                "updated_at": time.time(),
            }
        else:
            grid = _status_grid(provider)

        # Persistir explícitamente como "último scrapeo".
        _save_last_status_grid(provider, grid)

        # Emitir eventos ok/fail para la serie Plantas/Hora.
        ts = time.time()
        for item in grid.get("plants") or []:
            pid = str(item.get("plant_id") or "").strip()
            st = str(item.get("status") or "").strip()
            if not pid:
                continue
            if st == "ok":
                key = f"ok:{pid}:{job.started_at}"
                if key in job.seen_plant_events:
                    continue
                job.seen_plant_events.add(key)
                _append_plant_event(provider=provider, plant_id=pid, outcome="ok", ts=ts)
            elif st == "fail":
                key = f"fail:{pid}:{job.started_at}"
                if key in job.seen_plant_events:
                    continue
                job.seen_plant_events.add(key)
                _append_plant_event(provider=provider, plant_id=pid, outcome="fail", ts=ts)

        # Diagrama de flujo: Guarda local -> Envía copia (Supabase) + Excel
        # Actualizar automáticamente el reporte Excel local solo si la corrida capturó datos válidos
        if job.exit_code == 0 and int(grid.get("ok") or 0) > 0:
            try:
                curr_slot = _current_slot()
                if curr_slot:
                    with _report_lock:
                        _generate_or_update_report(slot=curr_slot)
            except Exception:
                pass
        elif job.exit_code != 0:
            try:
                from providers.system_logger import log_sys_event
                log_sys_event(
                    "ERROR",
                    "WEBUI",
                    f"[{provider.upper()}] Corrida finalizada con exit_code={job.exit_code} (ok={grid.get('ok')}/{grid.get('total')})",
                )
            except Exception:
                pass
    except Exception:
        return


def _basic_auth_expected() -> str | None:
    """Devuelve el token esperado "user:pass" o None si no hay auth configurada.

    Para habilitar Basic Auth, define:
      - WEBUI_BASIC_AUTH="usuario:password"
    o alternativamente:
      - WEBUI_USER="usuario" y WEBUI_PASS="password"
    """

    raw = (os.environ.get("WEBUI_BASIC_AUTH") or "").strip()
    if raw:
        return raw
    user = (os.environ.get("WEBUI_USER") or "").strip()
    pwd = (os.environ.get("WEBUI_PASS") or "").strip()
    if user and pwd:
        return f"{user}:{pwd}"
    return None


def _basic_auth_check(handler: BaseHTTPRequestHandler) -> bool:
    expected = _basic_auth_expected()
    if not expected:
        return True

    header = (handler.headers.get("Authorization") or "").strip()
    if not header.lower().startswith("basic "):
        return False

    token = header.split(" ", 1)[1].strip()
    try:
        decoded = base64.b64decode(token.encode("ascii"), validate=True).decode("utf-8")
    except Exception:
        return False
    return hmac.compare_digest(decoded, expected)


def _basic_auth_deny(handler: BaseHTTPRequestHandler) -> None:
    handler.send_response(401)
    handler.send_header("WWW-Authenticate", 'Basic realm="Voltguard"')
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.end_headers()
    handler.wfile.write(b"Unauthorized")


_profiles_lock = threading.Lock()


def _reload_dotenv_to_environ() -> None:
    """Recarga .env hacia os.environ para reflejar ediciones manuales sin reiniciar WebUI."""
    try:
        from dotenv import load_dotenv
        load_dotenv(dotenv_path=BASE_DIR / ".env", override=True)
    except Exception:
        pass


def _format_dotenv_value(value: Any) -> str:
    """Formatea un valor para .env protegiendo espacios o símbolos especiales (#, $, =, comillas)."""
    s = str("" if value is None else value).replace("\r", "").replace("\n", "")
    if not s:
        return ""
    needs_quote = any(ch in s for ch in (" ", "\t", "#", '"', "'", "$", "=")) or s != s.strip()
    if needs_quote:
        escaped = s.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return s


def _invalidate_provider_session(provider: str) -> None:
    if provider == "values":
        for fname in ("values.json", "values-cred-hash.txt", "values-monitors.json", "last-status-grid-values.json"):
            try:
                (STORAGE_DIR / fname).unlink(missing_ok=True)
            except Exception:
                pass
    elif provider == "growatt":
        try:
            (STORAGE_DIR / "growatt.json").unlink(missing_ok=True)
        except Exception:
            pass
    elif provider == "shinemonitor":
        try:
            (STORAGE_DIR / "shinemonitor.json").unlink(missing_ok=True)
        except Exception:
            pass


def _write_env_updates(body: dict[str, Any]) -> tuple[bool, list[str], str | None]:
    """Actualiza .env de forma segura validando procesos activos e invalidando sesiones viejas."""
    env_path = BASE_DIR / ".env"
    lines: list[str] = []
    if env_path.exists():
        with open(env_path, "r", encoding="utf-8") as f:
            lines = f.readlines()

    def _prev_env_val(key: str) -> str:
        for ln in lines:
            st = ln.strip()
            if st and not st.startswith("#") and "=" in st:
                ek, ev = st.split("=", 1)
                if ek.strip() == key:
                    val = ev.strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                        val = val[1:-1]
                        if ev.strip().startswith('"'):
                            val = val.replace('\\"', '"').replace("\\\\", "\\")
                    return val.strip()
        cur_v = os.environ.get(key)
        return str(cur_v).strip() if cur_v is not None else ""

    changed_providers: list[str] = []
    checks = [
        ("values", ("VALUES_USER", "VALUES_PASS", "VALUES_LOGIN_URL"), "Values"),
        ("growatt", ("GROWATT_USER", "GROWATT_PASS"), "Growatt"),
        ("shinemonitor", ("SHINE_USER", "SHINE_PASS"), "ShineMonitor"),
    ]
    for prov_key, keys_tuple, label in checks:
        if any(k in body and str(body[k]).strip() != _prev_env_val(k) for k in keys_tuple):
            try:
                if _job_status(prov_key).get("running"):
                    return (
                        False,
                        [],
                        f"{label} está ejecutándose en este momento. Detén la captura antes de cambiar de operador.",
                    )
            except Exception:
                pass
            changed_providers.append(prov_key)

    updated_keys: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in body:
                new_lines.append(f"{key}={_format_dotenv_value(body[key])}\n")
                updated_keys.add(key)
            else:
                new_lines.append(line)
        else:
            new_lines.append(line)

    for k, v in body.items():
        if k not in updated_keys:
            if new_lines and not new_lines[-1].endswith("\n"):
                new_lines[-1] += "\n"
            new_lines.append(f"{k}={_format_dotenv_value(v)}\n")

    tmp_path = env_path.with_suffix(".env.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.writelines(new_lines)
    tmp_path.replace(env_path)

    for k, v in body.items():
        os.environ[k] = str("" if v is None else v).replace("\r", "").replace("\n", "")

    for prov_key in changed_providers:
        _invalidate_provider_session(prov_key)

    return True, changed_providers, None


def _values_profiles_path() -> Path:
    return STORAGE_DIR / "values_profiles.json"


def _load_values_profiles() -> list[dict[str, Any]]:
    path = _values_profiles_path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore") or "[]")
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict) and str(x.get("user") or "").strip()]
    except Exception:
        pass
    return []


def _save_values_profiles(items: list[dict[str, Any]]) -> None:
    _ensure_storage()
    path = _values_profiles_path()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _profiles_public_view(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    active_user = (os.environ.get("VALUES_USER") or "").strip().lower()
    out: list[dict[str, Any]] = []
    for it in items:
        u = str(it.get("user") or "").strip()
        out.append({
            "id": str(it.get("id") or ""),
            "label": str(it.get("label") or u).strip(),
            "user": u,
            "is_active": bool(active_user and u.lower() == active_user),
            "has_password": bool(str(it.get("password") or "")),
            "updated_at": it.get("updated_at") or "",
        })
    return out


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        # Silenciar log ruidoso del servidor
        return

    def do_GET(self) -> None:
        if not _basic_auth_check(self):
            _basic_auth_deny(self)
            return

        # Asegurar reset diario del reporte.
        _ensure_report_reset_thread()

        parsed = urlparse(self.path)
        path = parsed.path

        # Rutas multipágina (mismo bundle JS/CSS)
        routes: dict[str, str] = {
            "/": "dashboard.html",
            "/index.html": "dashboard.html",
            "/dashboard": "dashboard.html",
            "/providers": "providers.html",
            "/reports": "reports.html",
            "/sqlite": "sqlite.html",
            "/logs": "logs.html",
            "/logs.html": "logs.html",
            "/settings": "settings.html",
            "/tunnel": "tunnel.html",
        }

        if path in routes:
            self._serve_file(WEB_DIR / routes[path], content_type="text/html; charset=utf-8")
            return

        if path in ("/report-view", "/api/report/pdf-view", "/api/report/view"):
            qs = parse_qs(parsed.query)
            slot = (qs.get("slot") or [""])[0]
            autoprint = (qs.get("autoprint") or [""])[0] == "1"
            html_content = _render_report_html_view(slot=slot, autoprint=autoprint)
            self._send_html(html_content)
            return

        if path == "/" or path == "/index.html":
            self._serve_file(WEB_DIR / "index.html", content_type="text/html; charset=utf-8")
            return

        if path == "/app.js":
            self._serve_file(WEB_DIR / "app.js", content_type="text/javascript; charset=utf-8")
            return

        if path == "/styles.css":
            self._serve_file(WEB_DIR / "styles.css", content_type="text/css; charset=utf-8")
            return

        if path in ("/rayo.ico", "/favicon.ico"):
            self._serve_file(WEB_DIR / "rayo.ico", content_type="image/x-icon")
            return

        if path == "/api/config":
            _reload_dotenv_to_environ()
            keys = [
                "SHINE_USER",
                "SHINE_PASS",
                "GROWATT_USER",
                "GROWATT_PASS",
                "VALUES_USER",
                "VALUES_PASS",
                "VALUES_LOGIN_URL",
                "VALUES_INSPECTION_URL",
                "HEADLESS",
                "BROWSER",
                "SHINE_DEFAULT_TIMEOUT_MS",
                "SHINE_NAV_TIMEOUT_MS",
                "VALUES_TURBO",
                "VALUES_DEFAULT_TIMEOUT_MS",
                "VALUES_NAV_TIMEOUT_MS",
                "VALUES_USE_DEVICE_LIST",
                "VALUES_LIMIT_MONITORS",
                "WEBUI_HOST",
                "WEBUI_PORT",
            ]
            env_summary = {
                k: {"value": os.environ.get(k), "defined_in_dotenv": _dotenv_defines(k)} for k in keys
            }
            version_str = "1.0.0"
            try:
                from providers.version_checker import get_local_version
                version_str = get_local_version()
            except Exception:
                pass

            _json_response(
                self,
                200,
                {
                    "version": version_str,
                    "auth_enabled": _basic_auth_expected() is not None,
                    "host": os.environ.get("WEBUI_HOST", "0.0.0.0"),
                    "port": int(os.environ.get("WEBUI_PORT", "8000")),
                    "local_ip": _get_local_ip(),
                    "local_url": f"http://{_get_local_ip()}:{int(os.environ.get('WEBUI_PORT', '8000'))}/",
                    "sqlite_files": _list_sqlite_files(),
                    "env": env_summary,
                    "providers": [
                        {"key": k, "label": v["label"], "script": v["script"], "log": v["log"]}
                        for k, v in PROVIDERS.items()
                    ],
                },
            )
            return

        if path == "/api/values/profiles":
            _reload_dotenv_to_environ()
            with _profiles_lock:
                items = _load_values_profiles()
            _json_response(
                self,
                200,
                {
                    "ok": True,
                    "active_user": (os.environ.get("VALUES_USER") or "").strip(),
                    "profiles": _profiles_public_view(items),
                },
            )
            return

        if path == "/api/metrics":
            _json_response(self, 200, _metrics())
            return

        if path == "/api/providers/monitors":
            result: dict[str, Any] = {}
            # ShineMonitor
            sm_path = STORAGE_DIR / "shinemonitor-plants.json"
            if sm_path.exists():
                try:
                    sm_data = json.loads(sm_path.read_text(encoding="utf-8", errors="ignore") or "{}")
                    sm_plants = sm_data.get("plants") or []
                    result["shinemonitor"] = {
                        "label": "ShineMonitor",
                        "count": len(sm_plants),
                        "captured_at": sm_data.get("captured_at", ""),
                        "items": [{"id": p.get("plant_id", ""), "name": p.get("name", "")} for p in sm_plants],
                    }
                except Exception:
                    result["shinemonitor"] = {"label": "ShineMonitor", "count": 0, "items": [], "error": "No se pudo leer el JSON"}
            else:
                result["shinemonitor"] = {"label": "ShineMonitor", "count": 0, "items": [], "error": "Archivo no encontrado"}

            # Growatt
            gw_path = STORAGE_DIR / "growatt-plants.json"
            if gw_path.exists():
                try:
                    gw_data = json.loads(gw_path.read_text(encoding="utf-8", errors="ignore") or "{}")
                    gw_plants = gw_data.get("dropdown_plants") or gw_data.get("home_plants") or []
                    result["growatt"] = {
                        "label": "Growatt",
                        "count": len(gw_plants),
                        "captured_at": gw_data.get("generated_at", ""),
                        "items": [{"id": str(p.get("id") or p.get("index", "")), "name": p.get("name", "")} for p in gw_plants],
                    }
                except Exception:
                    result["growatt"] = {"label": "Growatt", "count": 0, "items": [], "error": "No se pudo leer el JSON"}
            else:
                result["growatt"] = {"label": "Growatt", "count": 0, "items": [], "error": "Archivo no encontrado"}

            # Values
            vals_path = STORAGE_DIR / "values-monitors.json"
            if vals_path.exists():
                try:
                    vals_data = json.loads(vals_path.read_text(encoding="utf-8", errors="ignore") or "{}")
                    vals_monitors = vals_data.get("monitors") or []
                    result["values"] = {
                        "label": "Values",
                        "count": len(vals_monitors),
                        "captured_at": vals_data.get("captured_at", ""),
                        "items": [{"id": m.get("external_id", ""), "name": m.get("name", "")} for m in vals_monitors],
                    }
                except Exception:
                    result["values"] = {"label": "Values", "count": 0, "items": [], "error": "No se pudo leer el JSON"}
            else:
                result["values"] = {"label": "Values", "count": 0, "items": [], "error": "Archivo no encontrado"}

            _json_response(self, 200, result)
            return

        if path == "/api/report/status":
            _json_response(self, 200, _report_status())
            return

        if path == "/api/report/history":
            _json_response(self, 200, {"files": _report_history_list()})
            return

        if path == "/api/report/download":
            # Obtener parámetros de consulta
            qs = parse_qs(parsed.query)
            # Parámetro opcional 'slot' para generar el reporte del día actual
            slot = (qs.get("slot") or [""])[0]
            # Si no se especifica slot, usamos 'medianoche' como default
            if not slot:
                slot = "medianoche"
            # Generar o actualizar el reporte antes de servirlo (protegido por _report_lock)
            try:
                with _report_lock:
                    _generate_or_update_report(slot=slot)
            except Exception as e:
                # Si ocurre un error al generar, devolvemos respuesta de error
                _json_response(self, 500, {"error": f"Error al generar el reporte: {e}"})
                return
            # Nombre del archivo solicitado (por defecto el reporte actual)
            name = (qs.get("file") or [REPORT_FILENAME])[0]
            p = _safe_report_path(name)
            if not p or not p.exists() or not p.is_file():
                _json_response(self, 404, {"error": "archivo no encontrado"})
                return

            # Intentar servir o redireccionar via Supabase Storage URL
            try:
                from providers.supabase_client import get_supabase
                sb = get_supabase()
                if sb.is_enabled():
                    storage_url = sb.get_report_download_url(p.name)
                    if storage_url:
                        self.send_response(302)
                        self.send_header("Location", storage_url)
                        self.end_headers()
                        return
            except Exception:
                pass

            try:
                data = p.read_bytes()

                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="{p.name}"',
                )
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                _json_response(self, 400, {"error": f"{type(e).__name__}: {e}"})
            return

        if path == "/api/report/export":
            qs = parse_qs(parsed.query)
            slot = (qs.get("slot") or [""])[0]
            rid = (qs.get("rid") or [""])[0]
            try:
                with _report_lock:
                    # Si el navegador/túnel repite el mismo request (mismo rid),
                    # no generar múltiples copias en historial.
                    duplicate = bool(rid and _export_rid_seen(rid))
                    if not duplicate:
                        out_path = _generate_or_update_report(slot=slot)
                        _report_history_copy_from_current(slot=slot)
                        _export_rid_mark(rid)
                    else:
                        out_path = REPORT_PATH
                        if not out_path.exists():
                            out_path = _generate_or_update_report(slot=slot)
                slot_c = _canonical_slot(slot)
                slot_names_map = {
                    "manana": "Mañana",
                    "mediodia": "Medio Dia",
                    "tarde": "Tarde",
                    "medianoche": "MediaNoche",
                }
                slot_name = slot_names_map.get(slot_c, "Reporte")
                dl_filename = f"Reporte de Monitores_{slot_name}.xlsx"
                from urllib.parse import quote
                safe_filename = quote(dl_filename)

                data = out_path.read_bytes()
                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
                self.send_header(
                    "Content-Disposition",
                    f"attachment; filename*=UTF-8''{safe_filename}",
                )
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as e:
                _json_response(self, 400, {"error": f"{type(e).__name__}: {e}"})
            return

        if path == "/api/supabase/clean":
            try:
                from providers.supabase_client import get_supabase
                sb = get_supabase()
                res = sb.clean_old_records(days_to_keep=3)
                _json_response(self, 200, {"ok": res, "message": "Purga ejecutada exitosamente en Supabase"})
            except Exception as e:
                _json_response(self, 500, {"ok": False, "error": str(e)})
            return

        if path == "/api/supabase/validate":
            try:
                from providers.supabase_validator import validate_and_correct_supabase
                res = validate_and_correct_supabase()
                _json_response(self, 200, res)
            except Exception as e:
                _json_response(self, 500, {"ok": False, "error": str(e)})
            return


        if path == "/api/system-logs":
            try:
                from providers.system_logger import get_recent_logs
                logs = get_recent_logs(300)
                _json_response(self, 200, {"ok": True, "logs": logs, "timestamp": time.time()})
            except Exception as e:
                _json_response(self, 500, {"ok": False, "error": str(e)})
            return

        if path in ("/api/system-logs/clear", "/api/system-logs-clear"):
            try:
                from providers.system_logger import clear_session_logs
                clear_session_logs()
                _json_response(self, 200, {"ok": True})
            except Exception as e:
                _json_response(self, 500, {"ok": False, "error": str(e)})
            return

        if path == "/api/supabase/status":
            try:
                from providers.supabase_client import get_supabase, log_supabase_activity
                sb = get_supabase()
                enabled = sb.is_enabled()
            except Exception:
                enabled = False

            activities = []
            try:
                path_act = STORAGE_DIR / "supabase_activity.jsonl"
                if path_act.exists():
                    lines = path_act.read_text(encoding="utf-8", errors="ignore").splitlines()
                    for line in reversed(lines[-25:]):
                        line = line.strip()
                        if line:
                            try:
                                activities.append(json.loads(line))
                            except Exception:
                                pass
            except Exception:
                pass

            _json_response(self, 200, {
                "enabled": enabled,
                "connected": enabled,  # since client exists and key is loaded
                "activities": activities
            })
            return

        if path in ("/api/supabase/clear-activity", "/api/supabase/clear-logs"):
            try:
                path_act = STORAGE_DIR / "supabase_activity.jsonl"
                if path_act.exists():
                    path_act.write_text("", encoding="utf-8")
                _json_response(self, 200, {"ok": True})
            except Exception as e:
                _json_response(self, 500, {"ok": False, "error": str(e)})
            return

        if path == "/api/status-grid":
            qs = parse_qs(parsed.query)
            provider = (qs.get("provider") or ["shinemonitor"])[0].strip() or "shinemonitor"
            if provider not in ("growatt", "shinemonitor", "values"):
                _json_response(self, 400, {"error": "provider inválido"})
                return
            _json_response(self, 200, _status_grid(provider))
            return

        if path == "/api/network-load":
            qs = parse_qs(parsed.query)
            provider = (qs.get("provider") or ["shinemonitor"])[0].strip() or "shinemonitor"
            if provider not in ("growatt", "shinemonitor", "values"):
                _json_response(self, 400, {"error": "provider inválido"})
                return
            _json_response(self, 200, _network_load_series(provider))
            return

        if path == "/api/sqlite/files":
            _json_response(self, 200, {"files": _list_sqlite_files()})
            return

        if path == "/api/sqlite/tables":
            qs = parse_qs(parsed.query)
            db = (qs.get("db") or [""])[0]
            if not db:
                _json_response(self, 400, {"error": "db requerido"})
                return
            try:
                conn = _sqlite_open_by_name(db)
                try:
                    _json_response(self, 200, {"db": db, "tables": _sqlite_tables(conn)})
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
            except Exception as e:
                _json_response(self, 400, {"error": f"{type(e).__name__}: {e}"})
            return

        if path == "/api/sqlite/rows":
            qs = parse_qs(parsed.query)
            db = (qs.get("db") or [""])[0]
            table = (qs.get("table") or [""])[0]
            order_by = (qs.get("order_by") or [""])[0].strip() or None
            desc = ((qs.get("desc") or ["1"])[0].strip() != "0")
            try:
                limit = int((qs.get("limit") or ["100"])[0])
            except Exception:
                limit = 100
            try:
                offset = int((qs.get("offset") or ["0"])[0])
            except Exception:
                offset = 0
            limit = max(1, min(500, limit))
            offset = max(0, offset)

            if not db or not table:
                _json_response(self, 400, {"error": "db y table requeridos"})
                return
            try:
                conn = _sqlite_open_by_name(db)
                try:
                    data = _sqlite_rows(
                        conn,
                        table=table,
                        limit=limit,
                        offset=offset,
                        order_by=order_by,
                        desc=bool(desc),
                    )
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
                data.update({"db": db, "table": table, "order_by": order_by, "desc": bool(desc)})
                _json_response(self, 200, data)
            except Exception as e:
                _json_response(self, 400, {"error": f"{type(e).__name__}: {e}"})
            return

        if path == "/api/providers":
            _json_response(
                self,
                200,
                {
                    "providers": [
                        {"key": k, "label": v["label"], "script": v["script"], "log": v["log"]}
                        for k, v in PROVIDERS.items()
                    ]
                },
            )
            return

        if path == "/api/sync-status":
            try:
                status_file = STORAGE_DIR / "sync_status.json"
                if status_file.exists():
                    data = json.loads(status_file.read_text(encoding="utf-8"))
                    _json_response(self, 200, data)
                else:
                    _json_response(self, 200, {"status": "idle"})
            except Exception:
                _json_response(self, 200, {"status": "idle"})
            return

        if path == "/api/status":
            qs = parse_qs(parsed.query)
            provider = (qs.get("provider") or [""])[0]
            if provider:
                _json_response(self, 200, _job_status(provider))
            else:
                _json_response(self, 200, {k: _job_status(k) for k in PROVIDERS})
            return

        if path == "/api/log":
            qs = parse_qs(parsed.query)
            provider = (qs.get("provider") or [""])[0]
            pos_raw = (qs.get("pos") or ["0"])[0]
            try:
                pos = int(pos_raw)
            except Exception:
                pos = 0
            if not provider:
                _json_response(self, 400, {"error": "provider requerido"})
                return
            _json_response(self, 200, _read_log(provider, pos))
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        if not _basic_auth_check(self):
            _basic_auth_deny(self)
            return

        _ensure_report_reset_thread()
        parsed = urlparse(self.path)
        if parsed.path == "/api/run":
            body = _read_body_json(self)
            provider = str(body.get("provider") or "").strip().lower()
            if provider not in PROVIDERS:
                _json_response(self, 400, {"error": "provider inválido"})
                return

            status = _job_status(provider)
            if status.get("running"):
                _json_response(self, 409, {"error": "ya está ejecutándose", "status": status})
                return

            try:
                job = _start_job(provider)
            except Exception as e:
                _json_response(self, 500, {"error": f"no se pudo iniciar: {type(e).__name__}: {e}"})
                return

            _json_response(
                self,
                200,
                {
                    "ok": True,
                    "status": _job_status(job.provider),
                    "others_running": _other_running_providers(current=provider),
                },
            )
            return

        if parsed.path == "/api/settings/save":
            body = _read_body_json(self)
            try:
                ok, reset_providers, err = _write_env_updates(body)
                if not ok:
                    _json_response(self, 409, {"ok": False, "error": err})
                    return
                _json_response(self, 200, {"ok": True, "session_reset": reset_providers})
            except Exception as e:
                _json_response(self, 500, {"error": str(e)})
            return

        if parsed.path == "/api/values/profiles/add":
            body = _read_body_json(self)
            label = str(body.get("label") or "").strip()
            user = str(body.get("user") or "").strip()
            password = str(body.get("password") or "")
            activate = bool(body.get("activate", True))
            if not user or not password:
                _json_response(self, 400, {"ok": False, "error": "Usuario y contraseña son obligatorios."})
                return
            if not label:
                label = user.split("@")[0]

            now_iso = datetime.now().isoformat(timespec="seconds")
            import hashlib as _hl
            prof_id = _hl.sha1(user.lower().encode("utf-8"), usedforsecurity=False).hexdigest()[:12]

            with _profiles_lock:
                items = _load_values_profiles()
                found = False
                for it in items:
                    if str(it.get("user") or "").strip().lower() == user.lower():
                        it["id"] = str(it.get("id") or prof_id)
                        prof_id = it["id"]
                        it["label"] = label
                        it["user"] = user
                        it["password"] = password
                        it["updated_at"] = now_iso
                        found = True
                        break
                if not found:
                    items.append({
                        "id": prof_id,
                        "label": label,
                        "user": user,
                        "password": password,
                        "updated_at": now_iso,
                    })
                _save_values_profiles(items)

            activated = False
            reset_providers: list[str] = []
            if activate:
                ok, reset_providers, err = _write_env_updates({"VALUES_USER": user, "VALUES_PASS": password})
                if not ok:
                    _json_response(
                        self,
                        409,
                        {
                            "ok": False,
                            "saved": True,
                            "profile_id": prof_id,
                            "error": err,
                            "profiles": _profiles_public_view(items),
                        },
                    )
                    return
                activated = True

            _json_response(
                self,
                200,
                {
                    "ok": True,
                    "profile_id": prof_id,
                    "activated": activated,
                    "active_user": (os.environ.get("VALUES_USER") or "").strip(),
                    "session_reset": reset_providers,
                    "profiles": _profiles_public_view(items),
                },
            )
            return

        if parsed.path == "/api/values/profiles/activate":
            body = _read_body_json(self)
            prof_id = str(body.get("id") or "").strip()
            with _profiles_lock:
                items = _load_values_profiles()
                prof = next((x for x in items if str(x.get("id") or "") == prof_id), None)
            if not prof:
                _json_response(self, 404, {"ok": False, "error": "Operador no encontrado."})
                return
            ok, reset_providers, err = _write_env_updates(
                {"VALUES_USER": prof["user"], "VALUES_PASS": prof["password"]}
            )
            if not ok:
                _json_response(self, 409, {"ok": False, "error": err})
                return
            _json_response(
                self,
                200,
                {
                    "ok": True,
                    "active_user": prof["user"],
                    "session_reset": reset_providers,
                    "profiles": _profiles_public_view(items),
                },
            )
            return

        if parsed.path == "/api/values/profiles/delete":
            body = _read_body_json(self)
            prof_id = str(body.get("id") or "").strip()
            with _profiles_lock:
                items = _load_values_profiles()
                new_items = [x for x in items if str(x.get("id") or "") != prof_id]
                _save_values_profiles(new_items)
            _json_response(self, 200, {"ok": True, "profiles": _profiles_public_view(new_items)})
            return

        if parsed.path == "/api/values/profiles/test":
            body = _read_body_json(self)
            prof_id = str(body.get("id") or "").strip()
            user = str(body.get("user") or "").strip()
            password = str(body.get("password") or "")
            if prof_id:
                with _profiles_lock:
                    items = _load_values_profiles()
                    prof = next((x for x in items if str(x.get("id") or "") == prof_id), None)
                if not prof:
                    _json_response(self, 404, {"ok": False, "message": "Operador no encontrado."})
                    return
                user = str(prof.get("user") or "")
                password = str(prof.get("password") or "")
            try:
                from providers.values.common import test_values_credentials
                login_url = (os.environ.get("VALUES_LOGIN_URL") or "").strip() or None
                ok, msg = test_values_credentials(user, password, login_url=login_url)
                _json_response(self, 200, {"ok": ok, "message": msg})
            except Exception as e:
                _json_response(self, 500, {"ok": False, "message": str(e)})
            return

        if parsed.path == "/api/report/clear":
            try:
                with _report_lock:
                    _clear_report()
                _json_response(self, 200, {"ok": True})
            except Exception as e:
                _json_response(self, 400, {"error": f"{type(e).__name__}: {e}"})
            return

        if parsed.path == "/api/report/delete-all":
            try:
                _ensure_reports_dir()
                files_deleted = 0
                for p in REPORTS_DIR.glob("*.xlsx"):
                    if p.name == REPORT_FILENAME:
                        continue
                    try:
                        p.unlink(missing_ok=True)
                        files_deleted += 1
                    except Exception:
                        continue
                _json_response(self, 200, {"ok": True, "deleted": files_deleted})
            except Exception as e:
                _json_response(self, 400, {"error": f"{type(e).__name__}: {e}"})
            return

        if parsed.path == "/api/report/delete":
            body = _read_body_json(self)
            name = str(body.get("file") or "").strip()
            p = _safe_report_path(name)
            if not p or not p.exists() or not p.is_file():
                _json_response(self, 404, {"error": "archivo no encontrado"})
                return
            try:
                # Borrar archivo del historial
                p.unlink(missing_ok=True)
                _json_response(self, 200, {"ok": True})
            except Exception as e:
                _json_response(self, 400, {"error": f"{type(e).__name__}: {e}"})
            return

        if parsed.path == "/api/clear":
            body = _read_body_json(self)
            provider = str(body.get("provider") or "").strip().lower()
            if provider not in PROVIDERS:
                _json_response(self, 400, {"error": "provider inválido"})
                return
            _json_response(self, 200, _clear_log(provider))
            return

        if parsed.path == "/api/stop":
            body = _read_body_json(self)
            provider = str(body.get("provider") or "").strip().lower()
            if provider not in PROVIDERS:
                _json_response(self, 400, {"error": "provider inválido"})
                return
            _json_response(self, 200, _stop_job(provider))
            return
        if parsed.path == "/api/sqlite/drop-tables":
            body = _read_body_json(self)
            db_name = str(body.get("db") or "").strip()
            tables_to_drop = body.get("tables") or []
            if not db_name or not tables_to_drop:
                _json_response(self, 400, {"error": "Faltan parámetros: db y tables"})
                return
            if not isinstance(tables_to_drop, list):
                _json_response(self, 400, {"error": "tables debe ser una lista"})
                return
            try:
                conn_ro = _sqlite_open_by_name(db_name)
                try:
                    existing = {r[0] for r in conn_ro.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                finally:
                    conn_ro.close()
            except Exception as e:
                _json_response(self, 400, {"error": f"No se pudo abrir DB: {e}"})
                return
            protected = {"meta_plants", "meta_devices", "meta_monitors", "meta_columns", "plant_events", "sqlite_sequence"}
            safe_tables = [t for t in tables_to_drop if t in existing and t not in protected]
            if not safe_tables:
                _json_response(self, 400, {"error": "No hay tablas válidas para eliminar"})
                return
            dropped: list[str] = []
            errors: list[str] = []
            try:
                conn = _sqlite_open_rw_by_name(db_name)
                try:
                    for tbl in safe_tables:
                        try:
                            conn.execute(f'DROP TABLE IF EXISTS "{tbl}"')
                            for meta in ("meta_monitors", "meta_devices", "meta_columns"):
                                try:
                                    conn.execute(f'DELETE FROM "{meta}" WHERE table_name=?', (tbl,))
                                except Exception:
                                    pass
                            dropped.append(tbl)
                        except Exception as e:
                            errors.append(f"{tbl}: {e}")
                    conn.commit()
                finally:
                    conn.close()
            except Exception as e:
                _json_response(self, 500, {"error": f"Error al abrir DB para escritura: {e}"})
                return
            _json_response(self, 200, {
                "ok": True,
                "dropped": dropped,
                "errors": errors,
                "message": f"Eliminadas {len(dropped)} tabla(s)" + (f" con {len(errors)} error(es)" if errors else ""),
            })
            return

        self.send_response(404)
        self.end_headers()

    def _serve_file(self, path: Path, *, content_type: str) -> None:
        if not path.exists():
            self.send_response(404)
            self.end_headers()
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, content: str) -> None:
        data = content.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _get_local_ip() -> str:
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        import sys
        exc_type, exc_val, exc_tb = sys.exc_info()
        if exc_type in (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
            return
        super().handle_error(request, client_address)


def main() -> None:
    host = os.environ.get("WEBUI_HOST", "0.0.0.0")
    port = int(os.environ.get("WEBUI_PORT", "8000"))

    # Limpiar logs de sesión y actividades de Supabase al iniciar el servidor WebUI
    try:
        path_act = STORAGE_DIR / "supabase_activity.jsonl"
        if path_act.exists():
            path_act.write_text("", encoding="utf-8")
        from providers.system_logger import clear_session_logs, SystemLogger
        clear_session_logs()
        SystemLogger.get_instance().log_startup()
    except Exception:
        pass

    # Comprobar actualizaciones en segundo plano
    try:
        from providers.version_checker import check_for_updates
        threading.Thread(target=check_for_updates, daemon=True).start()
    except Exception:
        pass

    # Limpiar estado anterior al arrancar (logs y progreso a 0)
    for p in PROVIDERS:
        _clear_log(p)

    if not WEB_DIR.exists():
        raise SystemExit("No existe carpeta webui/")

    server = QuietThreadingHTTPServer((host, port), Handler)
    local_ip = _get_local_ip()
    print(f"Web UI (Local): http://localhost:{port}/")
    if local_ip != "127.0.0.1":
        print(f"Web UI (Red Local): http://{local_ip}:{port}/")
    server.serve_forever()


if __name__ == "__main__":
    main()
