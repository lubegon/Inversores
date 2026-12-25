from __future__ import annotations

import logging
import os
import socket
from datetime import datetime
from pathlib import Path
from typing import Any

# Intentar importar la librería oficial de Supabase
try:
    from supabase import Client, create_client
    HAS_SUPABASE_LIB = True
except ImportError:
    HAS_SUPABASE_LIB = False
    Client = Any

import json
import ssl
import urllib.request

logger = logging.getLogger("supabase_client")


def _get_hostname() -> str:
    try:
        return socket.gethostname()
# Creado por Luis G.
    except Exception:
        return os.getenv("COMPUTERNAME") or os.getenv("HOSTNAME") or "Desconocida"


def _get_client_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _get_version() -> str:
    try:
        from providers.version_checker import get_local_version
        return get_local_version()
    except Exception:
        return "1.0.0"


def _sanitize_storage_key(name: str) -> str:
    """Normaliza una clave de objeto para Supabase Storage a ASCII seguro."""
    import re
    import unicodedata

    raw = unicodedata.normalize("NFKD", str(name or ""))
    ascii_only = "".join(ch for ch in raw if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^A-Za-z0-9._/ -]+", "_", ascii_only)
    cleaned = re.sub(r"[ ]+", " ", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned)
    cleaned = cleaned.strip().lstrip("/")
    return cleaned or "report.xlsx"


DEFAULT_SUPABASE_URL = "https://zlepfamahxmplaocfcwx.supabase.co"
DEFAULT_SUPABASE_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InpsZXBmYW1haHhtcGxhb2NmY3d4Iiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODYwNDcwMDMsImV4cCI6MjEwMTYyMzAwM30.JU3NLceSoNLZ434yM0X32IQjPB5_RLG_wEArTQ7EFHE"


class _UrllibSupabaseTable:
    def __init__(self, manager: SupabaseManager, table_name: str) -> None:
        self.manager = manager
        self.table_name = table_name
        self._payload: Any = None
        self._action: str = "POST"
        self._on_conflict: str | None = None

    def insert(self, payload: dict | list) -> _UrllibSupabaseTable:
        self._payload = payload
        self._action = "POST"
        self._on_conflict = None
        return self

    def upsert(self, payload: dict | list, on_conflict: str | None = None) -> _UrllibSupabaseTable:
        self._payload = payload
        self._action = "POST"
        self._on_conflict = on_conflict
        return self

    def execute(self) -> Any:
        url = f"{self.manager.url.rstrip('/')}/rest/v1/{self.table_name}"
        if self._on_conflict:
            url += f"?on_conflict={self._on_conflict}"

        headers = {
            "apikey": self.manager.key,
            "Authorization": f"Bearer {self.manager.key}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates" if self._on_conflict else "return=minimal",
        }

        data_bytes = json.dumps([self._payload] if isinstance(self._payload, dict) else self._payload).encode("utf-8")
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=self._action)

        ctx = ssl._create_unverified_context()
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            return resp.read()


class _UrllibSupabaseClient:
    def __init__(self, manager: SupabaseManager) -> None:
        self.manager = manager

    def table(self, table_name: str) -> _UrllibSupabaseTable:
        return _UrllibSupabaseTable(self.manager, table_name)


def log_supabase_activity(action: str, status: str, detail: str, provider: str = "webui") -> None:
    try:
        storage_dir = Path(__file__).resolve().parent.parent / "storage"
        storage_dir.mkdir(parents=True, exist_ok=True)
        path = storage_dir / "supabase_activity.jsonl"
        rec = {
            "timestamp": datetime.now().isoformat(),
            "action": action,
            "status": status,
            "detail": detail,
            "provider": provider,
        }
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        # Registrar también en el Logger del Sistema (.bat a cierre)
        try:
            from providers.system_logger import log_sys_event
            level = "ERROR" if status == "error" else "INFO"
            log_sys_event(level, "SUPABASE", f"[{action.upper()}] {detail} ({provider})")
        except Exception:
            pass
    except Exception:
        pass


class SupabaseManager:
    """Administrador centralizado de la conexion e ingesta de datos con Supabase.
    
    Diseno resiliente: Si Supabase no esta configurado o la red falla, los metodos
    capturan los errores de forma silenciosa/logueada para que los scrapers continúen
    su ejecucion guardando en SQLite local.
    """

    _instance: SupabaseManager | None = None

    def __init__(self) -> None:
        self.url: str = os.getenv("SUPABASE_URL", "").strip()
        self.key: str = os.getenv("SUPABASE_KEY", "").strip()
        # service_role key omite RLS — necesario para Storage si el bucket no es público
        self.service_key: str = os.getenv("SUPABASE_SERVICE_KEY", "").strip()
        self.bucket_name: str = os.getenv("SUPABASE_STORAGE_BUCKET", "reports").strip()

        if not self.url or "tu-proyecto" in self.url:
            self.url = DEFAULT_SUPABASE_URL
        if not self.key or "tu-anon" in self.key:
            self.key = DEFAULT_SUPABASE_KEY

        self.client: Any = None
        self._disabled_warned: bool = False
        self._rls_storage_warned: bool = False

        if HAS_SUPABASE_LIB and self.url and self.key:
            try:
                self.client = create_client(self.url, self.key)
            except Exception as exc:
                logger.warning(f"No se pudo inicializar cliente Supabase oficial: {exc}")
                self.client = _UrllibSupabaseClient(self)
        elif self.url and self.key:
            self.client = _UrllibSupabaseClient(self)

        # Si hay service_role key disponible, intentar hacer el bucket público al inicio
        if self.client and self.service_key:
            self._ensure_bucket_public()

    @classmethod
    def get_instance(cls) -> SupabaseManager:
        if cls._instance is None or cls._instance.client is None:
            cls._instance = SupabaseManager()
        return cls._instance

    def is_enabled(self) -> bool:
        return self.client is not None

    @property
    def _storage_auth_key(self) -> str:
        """Retorna el mejor key disponible para operaciones de Storage.
        Prefiere service_role (sin RLS) sobre anon (con RLS)."""
        return self.service_key if self.service_key else self.key

    def _ensure_bucket_public(self) -> None:
        """Intenta hacer el bucket público usando el service_role key.
        Solo se ejecuta si service_key está disponible."""
        if not self.service_key:
            return
        try:
            import urllib.request as _r, ssl as _s, json as _j
            ctx = _s._create_unverified_context()
            body = _j.dumps({"public": True}).encode()
            req = _r.Request(
                f"{self.url.rstrip('/')}/storage/v1/bucket/{self.bucket_name}",
                data=body, method="PUT",
                headers={
                    "Authorization": f"Bearer {self.service_key}",
                    "apikey": self.service_key,
                    "Content-Type": "application/json",
                },
            )
            with _r.urlopen(req, timeout=8, context=ctx):
                logger.info(f"[Supabase Storage] Bucket '{self.bucket_name}' configurado como público.")
        except Exception:
            pass  # Silencioso — no es crítico

    def _log_unconfigured_once(self) -> None:
        pass

    def save_plant(
        self,
        provider: str,
        plant_id: str,
        name: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        if not self.is_enabled():
            return False
        try:
            meta = dict(metadata or {})
            if "hostname" not in meta:
                meta["hostname"] = _get_hostname()
            payload = {
                "provider": provider,
                "plant_id": str(plant_id),
                "name": name or str(plant_id),
                "metadata": meta,
                "updated_at": datetime.now().isoformat(),
            }
            self.client.table("monitors_plants").upsert(
                payload, on_conflict="provider,plant_id"
            ).execute()
            log_supabase_activity("upsert_plant", "success", f"Planta {name or plant_id} guardada", provider)
            return True
        except Exception as exc:
            logger.error(f"[Supabase] Error guardando planta ({provider}/{plant_id}): {exc}")
            log_supabase_activity("upsert_plant", "error", f"Planta {name or plant_id}: {exc}", provider)
            return False

    def save_device(
        self,
        provider: str,
        plant_id: str,
        device_key: str,
        device_name: str = "",
        device_type: str = "Inverter",
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        if not self.is_enabled():
            return False
        try:
            meta = dict(metadata or {})
            if "hostname" not in meta:
                meta["hostname"] = _get_hostname()
            payload = {
                "provider": provider,
                "plant_id": str(plant_id),
                "device_key": str(device_key),
                "device_name": device_name or str(device_key),
                "device_type": device_type,
                "metadata": meta,
            }
            self.client.table("devices").upsert(
                payload, on_conflict="provider,device_key"
            ).execute()
            log_supabase_activity("upsert_device", "success", f"Dispositivo {device_name or device_key} guardado", provider)
            return True
        except Exception as exc:
            logger.error(f"[Supabase] Error guardando dispositivo ({device_key}): {exc}")
            log_supabase_activity("upsert_device", "error", f"Dispositivo {device_key}: {exc}", provider)
            return False

    def save_plants_batch(self, plants: list[dict[str, Any]]) -> int:
        if not self.is_enabled() or not plants:
            return 0
        hostname = _get_hostname()
        now_iso = datetime.now().isoformat()
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for p in plants:
            prov = str(p.get("provider") or "unknown")
            pid = str(p.get("plant_id") or "").strip()
            if not pid:
                continue
            meta = dict(p.get("metadata") or {})
            meta.setdefault("hostname", hostname)
            by_key[(prov, pid)] = {
                "provider": prov,
                "plant_id": pid,
                "name": str(p.get("name") or pid),
                "metadata": meta,
                "updated_at": now_iso,
            }
        payload_list = list(by_key.values())
        if not payload_list:
            return 0
        try:
            self.client.table("monitors_plants").upsert(payload_list, on_conflict="provider,plant_id").execute()
            log_supabase_activity("upsert_plants_batch", "success", f"Lote de {len(payload_list)} plantas guardado", payload_list[0]["provider"])
            return len(payload_list)
        except Exception as exc:
            logger.error(f"[Supabase] Error guardando lote de plantas: {exc}")
            return 0

    def save_devices_batch(self, devices: list[dict[str, Any]]) -> int:
        if not self.is_enabled() or not devices:
            return 0
        hostname = _get_hostname()
        by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for d in devices:
            prov = str(d.get("provider") or "unknown")
            dk = str(d.get("device_key") or "").strip()
            if not dk:
                continue
            meta = dict(d.get("metadata") or {})
            meta.setdefault("hostname", hostname)
            by_key[(prov, dk)] = {
                "provider": prov,
                "plant_id": str(d.get("plant_id") or ""),
                "device_key": dk,
                "device_name": str(d.get("device_name") or dk),
                "device_type": str(d.get("device_type") or "Inverter"),
                "metadata": meta,
            }
        payload_list = list(by_key.values())
        if not payload_list:
            return 0
        try:
            self.client.table("devices").upsert(payload_list, on_conflict="provider,device_key").execute()
            log_supabase_activity("upsert_devices_batch", "success", f"Lote de {len(payload_list)} dispositivos guardado", payload_list[0]["provider"])
            return len(payload_list)
        except Exception as exc:
            logger.error(f"[Supabase] Error guardando lote de dispositivos: {exc}")
            return 0

    def save_telemetry_reading(
        self,
        provider: str = "unknown",
        device_key: str = "",
        update_time: str = "",
        status: str = "",
        metrics: dict[str, Any] | None = None,
        inserted_at: str | None = None,
        plant_id: str | None = None,
        raw_data: Any = None,
        **kwargs: Any,
    ) -> bool:
        if not self.is_enabled():
            return False
        try:
            m = dict(metrics or {})
            if "client_host" not in m:
                m["client_host"] = _get_hostname()
            if "client_version" not in m:
                m["client_version"] = _get_version()
            if "client_ip" not in m:
                m["client_ip"] = _get_client_ip()
            if plant_id and "plant_id" not in m:
                m["plant_id"] = str(plant_id)

            prov = provider or kwargs.get("provider", "unknown")
            dev_k = device_key or kwargs.get("device_key", "")

            payload = {
                "provider": prov,
                "device_key": str(dev_k),
                "update_time": update_time or "",
                "status": status or "",
                "metrics": m,
            }
            if inserted_at:
                payload["inserted_at"] = inserted_at

            self.client.table("telemetry_readings").insert(payload).execute()
            log_supabase_activity("insert_telemetry", "success", f"Lectura de {dev_k} enviada", prov)
            return True
        except Exception as exc:
            logger.error(f"[Supabase] Error guardando lectura telemétrica ({device_key}): {exc}")
            log_supabase_activity("insert_telemetry", "error", f"Dispositivo {device_key}: {exc}", provider)
            return False

    def save_telemetry_readings_batch(
        self,
        readings: list[dict[str, Any]],
        chunk_size: int = 50,
    ) -> int:
        """Guarda un lote de lecturas telemétricas en Supabase en peticiones HTTP masivas de alta velocidad."""
        if not self.is_enabled() or not readings:
            return 0
        hostname = _get_hostname()
        version = _get_version()
        client_ip = _get_client_ip()

        prepared: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, str]] = set()
        for r in readings:
            prov_k = str(r.get("provider", "unknown"))
            dev_k = str(r.get("device_key", "")).strip()
            upd_k = str(r.get("update_time", "") or "").strip()
            if not dev_k:
                continue
            dedup_key = (prov_k, dev_k, upd_k)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            m = dict(r.get("metrics") or {})
            if "client_host" not in m:
                m["client_host"] = hostname
            if "client_version" not in m:
                m["client_version"] = version
            if "client_ip" not in m:
                m["client_ip"] = client_ip
            plant_id = r.get("plant_id")
            if plant_id and "plant_id" not in m:
                m["plant_id"] = str(plant_id)

            payload = {
                "provider": r.get("provider", "unknown"),
                "device_key": str(r.get("device_key", "")),
                "update_time": r.get("update_time", "") or "",
                "status": r.get("status", "") or "",
                "metrics": m,
            }
            if r.get("inserted_at"):
                payload["inserted_at"] = r["inserted_at"]
            prepared.append(payload)

        total_inserted = 0
        for i in range(0, len(prepared), chunk_size):
            chunk = prepared[i : i + chunk_size]
            try:
                self.client.table("telemetry_readings").insert(chunk).execute()
                total_inserted += len(chunk)
                log_supabase_activity(
                    "insert_telemetry_batch",
                    "success",
                    f"Lote de {len(chunk)} lecturas enviado",
                    chunk[0]["provider"] if chunk else "unknown",
                )
            except Exception as exc:
                logger.error(f"[Supabase] Error en inserción masiva ({len(chunk)} elementos): {exc}")
                log_supabase_activity("insert_telemetry_batch", "error", f"Error lote {len(chunk)}: {exc}", "unknown")
                # Fallback: intentar uno por uno si el lote fue rechazado
                for single in chunk:
                    try:
                        self.client.table("telemetry_readings").insert(single).execute()
                        total_inserted += 1
                    except Exception:
                        pass
        return total_inserted

    def save_plant_event(
        self,
        provider: str,
        plant_id: str,
        event_type: str,
        message: str,
        inserted_at: str | None = None,
    ) -> bool:
        if not self.is_enabled():
            return False
        try:
            payload = {
                "provider": provider,
                "plant_id": str(plant_id),
                "event_type": event_type,
                "message": message,
            }
            if inserted_at:
                payload["inserted_at"] = inserted_at

            self.client.table("plant_events").insert(payload).execute()
            log_supabase_activity("insert_event", "success", f"Evento de planta {plant_id}: {message}", provider)
            return True
        except Exception as exc:
            logger.error(f"[Supabase] Error guardando evento ({provider}/{plant_id}): {exc}")
            log_supabase_activity("insert_event", "error", f"Planta {plant_id}: {exc}", provider)
            return False

    def upload_report_file(self, file_path: str | Path, destination_name: str | None = None) -> str | None:
        """Sube un archivo de reporte (Excel/CSV) a Supabase Storage y retorna su URL publica/firmada.

        Combina el SDK oficial de Supabase con fallback REST directo para asegurar
        la compatibilidad total y evitar errores HTTP 400 cuando el archivo ya existe.
        """
        if not self.is_enabled():
            return None
        path = Path(file_path)
        if not path.exists() or path.stat().st_size == 0:
            logger.error(f"[Supabase Storage] Archivo no existe o está vacío (0 bytes): {file_path}")
            log_supabase_activity("upload_report", "error", f"Archivo no existe o vacio: {file_path}", "webui")
            return None

        dest = _sanitize_storage_key(destination_name or path.name)
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if str(dest).lower().endswith(".csv"):
            content_type = "text/csv"

        try:
            with open(path, "rb") as f:
                file_bytes = f.read()

            uploaded = False
            last_err = ""

            # Método 1: SDK Oficial (upload con x-upsert o update si ya existe)
            try:
                self.client.storage.from_(self.bucket_name).upload(
                    path=dest,
                    file=file_bytes,
                    file_options={"x-upsert": "true", "content-type": content_type},
                )
                uploaded = True
            except Exception as e1:
                last_err = str(e1)
                try:
                    self.client.storage.from_(self.bucket_name).update(
                        path=dest,
                        file=file_bytes,
                        file_options={"content-type": content_type},
                    )
                    uploaded = True
                except Exception as e2:
                    last_err = str(e2)

            # Método 2: REST directo (prefiere service_role para evitar 403 RLS)
            if not uploaded:
                import urllib.request as _urlreq
                import urllib.error as _urlerr
                import ssl as _ssl
                from urllib.parse import quote as _urlquote

                quoted_dest = _urlquote(str(dest), safe="/")
                storage_url = f"{self.url.rstrip('/')}/storage/v1/object/{self.bucket_name}/{quoted_dest}"
                headers = {
                    "Authorization": f"Bearer {self._storage_auth_key}",
                    "apikey": self._storage_auth_key,
                    "Content-Type": content_type,
                    "x-upsert": "true",
                }
                ctx = _ssl._create_unverified_context()
                for method in ("POST", "PUT"):
                    try:
                        req = _urlreq.Request(storage_url, data=file_bytes, method=method, headers=headers)
                        with _urlreq.urlopen(req, timeout=20, context=ctx) as resp:
                            resp.read()
                            if 200 <= getattr(resp, "status", 200) < 300:
                                uploaded = True
                                break
                    except _urlerr.HTTPError as he:
                        detail = ""
                        try:
                            detail = he.read().decode("utf-8", errors="ignore")[:240]
                        except Exception:
                            pass
                        last_err = f"HTTP {he.code}: {detail or he.reason}"
                    except Exception as re_err:
                        last_err = str(re_err)

            if not uploaded:
                if "403" in last_err or "Unauthorized" in last_err or "row-level security" in last_err.lower():
                    if not self._rls_storage_warned:
                        self._rls_storage_warned = True
                        logger.error(
                            f"[Supabase Storage] Error 403 RLS al subir '{dest}'. "
                            f"Configura SUPABASE_SERVICE_KEY local o policy de INSERT para 'anon' en bucket '{self.bucket_name}'."
                        )
                        log_supabase_activity(
                            "upload_report",
                            "error",
                            f"Error 403 RLS: el bucket '{self.bucket_name}' requiere SUPABASE_SERVICE_KEY o policy INSERT",
                            "webui",
                        )
                    else:
                        logger.warning(
                            f"[Supabase Storage] Omitiendo subida '{dest}' "
                            f"(403 RLS pendiente de policy en bucket '{self.bucket_name}')"
                        )
                else:
                    logger.error(f"[Supabase Storage] Error subiendo reporte {dest}: {last_err}")
                    log_supabase_activity("upload_report", "error", f"Error subiendo {dest}: {last_err}", "webui")
                return None

            # Obtener URL pública
            public_url = self.client.storage.from_(self.bucket_name).get_public_url(dest)
            logger.info(f"[Supabase Storage] Reporte subido exitosamente: {public_url}")
            log_supabase_activity("upload_report", "success", f"Reporte {dest} subido", "webui")
            return public_url
        except Exception as exc:
            err_msg = str(exc)
            if "403" in err_msg or "Unauthorized" in err_msg or "row-level security" in err_msg.lower():
                if not self._rls_storage_warned:
                    self._rls_storage_warned = True
                    logger.error(
                        f"[Supabase Storage] Error 403 RLS al subir '{dest}'. "
                        f"Ve a Supabase Dashboard → Storage → {self.bucket_name} → Policies "
                        f"y agrega una policy de INSERT para el rol 'anon'."
                    )
                    log_supabase_activity("upload_report", "error", f"Error 403 RLS: el bucket '{self.bucket_name}' requiere policy de INSERT para anon", "webui")
                else:
                    logger.warning(
                        f"[Supabase Storage] Omitiendo subida '{dest}' "
                        f"(403 RLS pendiente de policy en bucket '{self.bucket_name}')"
                    )
            else:
                logger.error(f"[Supabase Storage] Error subiendo reporte {dest}: {exc}")
                log_supabase_activity("upload_report", "error", f"Error subiendo {dest}: {exc}", "webui")
            return None

    def get_report_download_url(self, filename: str) -> str | None:
        """Obtiene la URL de descarga para un reporte en Supabase Storage (signed -> public fallback)."""
        if not self.is_enabled():
            return None
        from urllib.parse import quote as _urlquote

        safe_name = _sanitize_storage_key(filename)

        # 1) Intentar Signed URL de 1 hora (puede fallar con clave anon cuando hay RLS)
        try:
            signed = self.client.storage.from_(self.bucket_name).create_signed_url(safe_name, 3600)
            if signed and isinstance(signed, dict) and signed.get("signedUrl"):
                log_supabase_activity("get_download_url", "success", f"Generada URL firmada para {safe_name}", "webui")
                return signed["signedUrl"]
        except Exception:
            pass

        # 2) Fallback limpio a URL pública del bucket
        try:
            url = self.client.storage.from_(self.bucket_name).get_public_url(safe_name)
            if url:
                log_supabase_activity("get_download_url", "success", f"Generada URL pública para {safe_name}", "webui")
                return url
        except Exception:
            pass

        try:
            quoted = _urlquote(str(safe_name), safe="/")
            url = f"{self.url.rstrip('/')}/storage/v1/object/public/{self.bucket_name}/{quoted}"
            log_supabase_activity("get_download_url", "success", f"Generada URL pública directa para {safe_name}", "webui")
            return url
        except Exception as exc:
            logger.error(f"[Supabase Storage] Error obteniendo URL para {safe_name}: {exc}")
            log_supabase_activity("get_download_url", "error", f"Error obteniendo URL para {safe_name}: {exc}", "webui")
            return None

    def clean_old_records(self, days_to_keep: int = 3) -> bool:
        """Elimina lecturas telemétricas y eventos de Supabase con más de X días de antigüedad."""
        if not self.is_enabled():
            return False
        try:
            from datetime import timedelta, timezone
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days_to_keep)).isoformat()

            # Intentar RPC si la función almacenada existe
            try:
                self.client.rpc("clean_old_telemetry_readings", {"days_to_keep": days_to_keep}).execute()
                log_supabase_activity("cleanup", "success", f"Ejecutada función de purga RPC ({days_to_keep} días)", "system")
                return True
            except Exception:
                pass

            # Fallback vía API REST directa
            import urllib.request as _r, ssl as _s
            headers = {
                "Authorization": f"Bearer {self.service_key or self.key}",
                "apikey": self.service_key or self.key,
            }
            ctx = _s._create_unverified_context()

            # Purga en telemetry_readings
            url_tel = f"{self.url.rstrip('/')}/rest/v1/telemetry_readings?inserted_at=lt.{cutoff}"
            req_tel = _r.Request(url_tel, method="DELETE", headers=headers)
            with _r.urlopen(req_tel, timeout=10, context=ctx) as resp:
                resp.read()

            # Purga en plant_events
            url_ev = f"{self.url.rstrip('/')}/rest/v1/plant_events?inserted_at=lt.{cutoff}"
            req_ev = _r.Request(url_ev, method="DELETE", headers=headers)
            with _r.urlopen(req_ev, timeout=10, context=ctx) as resp:
                resp.read()

            log_supabase_activity("cleanup", "success", f"Purga de registros antiguos completada (anteriores a {cutoff})", "system")
            return True
        except Exception as exc:
            logger.error(f"[Supabase Cleanup] Error ejecutando purga: {exc}")
            log_supabase_activity("cleanup", "error", f"Error en purga: {exc}", "system")
            return False


# Singleton conveniente para usar en todo el proyecto
get_supabase = SupabaseManager.get_instance


def save_plant(*args, **kwargs) -> bool:
    return SupabaseManager.get_instance().save_plant(*args, **kwargs)


def save_device(*args, **kwargs) -> bool:
    return SupabaseManager.get_instance().save_device(*args, **kwargs)


def save_telemetry_reading(*args, **kwargs) -> bool:
    return SupabaseManager.get_instance().save_telemetry_reading(*args, **kwargs)


def save_telemetry_readings_batch(*args, **kwargs) -> int:
    return SupabaseManager.get_instance().save_telemetry_readings_batch(*args, **kwargs)


def save_plant_event(*args, **kwargs) -> bool:
    return SupabaseManager.get_instance().save_plant_event(*args, **kwargs)


def save_plants_batch(plants: list[dict[str, Any]]) -> int:
    return SupabaseManager.get_instance().save_plants_batch(plants)


def save_devices_batch(devices: list[dict[str, Any]]) -> int:
    return SupabaseManager.get_instance().save_devices_batch(devices)
