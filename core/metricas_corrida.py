from __future__ import annotations

import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator

from config import OUT_DIR

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

_LOCK = threading.RLock()


def _obtener_id_corrida() -> str:
    run_id = str(os.getenv("GITHUB_RUN_ID", "")).strip()
    if run_id:
        attempt = str(os.getenv("GITHUB_RUN_ATTEMPT", "1")).strip() or "1"
        return f"github-{run_id}-attempt-{attempt}"
    local_id = str(os.getenv("PIPELINE_RUN_ID", "")).strip()
    if not local_id:
        local_id = uuid.uuid4().hex
        os.environ["PIPELINE_RUN_ID"] = local_id
    return f"local-{local_id}"


# The supervisor starts scraper_runner.py with cwd=OUT_DIR.  Resolve every
# metrics path against the repository root so parent and child processes share
# exactly one file regardless of their current working directory.
_REPOSITORY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _resolver_ruta_desde_raiz(ruta: str) -> str:
    ruta = os.path.expanduser(str(ruta or "").strip())
    if not ruta:
        raise ValueError("La ruta de métricas no puede estar vacía.")
    if os.path.isabs(ruta):
        return os.path.normpath(ruta)
    return os.path.abspath(os.path.join(_REPOSITORY_ROOT, ruta))


RUN_ID = _obtener_id_corrida()
_RUN_ID_SAFE = re.sub(r"[^a-zA-Z0-9_.-]", "_", RUN_ID)
_RUTA_METRICAS_CONFIGURADA = os.getenv("PIPELINE_METRICS_FILE", "").strip()
METRICS_FILE = _resolver_ruta_desde_raiz(
    _RUTA_METRICAS_CONFIGURADA
    or os.path.join(OUT_DIR, f"metricas_corrida_{_RUN_ID_SAFE}.json")
)


def _metricas_vacias() -> Dict[str, Any]:
    return {
        "run_id": RUN_ID,
        "gemini": {"llamadas": 0, "cache_hits": 0, "tokens_in": 0, "tokens_out": 0},
        "supabase": {"filas_subidas": 0, "filas_repetidas": 0, "lotes_enviados": 0},
        "scraping": {
            "scrapers_finalizados": 0,
            "scrapers_interrumpidos": 0,
            "scrapers_fallidos": 0,
            "filas_sqlite_nuevas": 0,
            "urls_registradas": 0,
            "productos_ingesta_validos": 0,
            "productos_actualizados": 0,
            "productos_insertados": 0,
            "productos_sin_cambios": 0,
            "productos_catalogo_validos": 0,
            "productos_rechazados_ingesta": 0,
        },
        "catalogo": {
            "filas_evaluadas_sync": 0,
            "productos_nuevos_confirmados": 0,
            "productos_actualizados_confirmados": 0,
            "productos_ya_existentes": 0,
            "productos_rechazados_calidad": 0,
            "productos_revision_mercado": 0,
            "productos_fuera_mercado": 0,
            "productos_error_sync": 0,
            "observaciones_pendientes_sync": 0,
            "observaciones_rechazadas": 0,
            "observaciones_sincronizadas": 0,
        },
        "sync_por_db": {},
        "guardian": {"reparaciones_por_tienda": {}, "firmas_reparacion": {}},
    }


@contextmanager
def _bloqueo_archivo() -> Iterator[None]:
    os.makedirs(os.path.dirname(os.path.abspath(METRICS_FILE)), exist_ok=True)
    with open(METRICS_FILE + ".lock", "a+", encoding="utf-8") as lock_file:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _leer_metricas() -> Dict[str, Any]:
    data = _metricas_vacias()
    try:
        with open(METRICS_FILE, "r", encoding="utf-8") as f:
            guardadas = json.load(f)
        if isinstance(guardadas, dict) and guardadas.get("run_id") == RUN_ID:
            for seccion in ("gemini", "supabase", "scraping", "catalogo", "guardian"):
                if isinstance(guardadas.get(seccion), dict):
                    data[seccion].update(guardadas[seccion])
            if isinstance(guardadas.get("sync_por_db"), dict):
                data["sync_por_db"].update(guardadas["sync_por_db"])
    except (OSError, ValueError, TypeError):
        pass
    return data


def _guardar_metricas(data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(METRICS_FILE)), exist_ok=True)
    temporal = f"{METRICS_FILE}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(temporal, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporal, METRICS_FILE)
    finally:
        if os.path.exists(temporal):
            try:
                os.remove(temporal)
            except OSError:
                pass


def obtener_metricas_corrida() -> Dict[str, Any]:
    with _LOCK:
        with _bloqueo_archivo():
            return _leer_metricas()


def incrementar_metricas_corrida(seccion: str, incrementos: Dict[str, int]) -> Dict[str, Any]:
    if seccion not in {"gemini", "supabase", "scraping", "catalogo"}:
        raise ValueError(f"Sección de métricas no permitida: {seccion}")
    with _LOCK:
        with _bloqueo_archivo():
            data = _leer_metricas()
            for clave, valor in incrementos.items():
                data[seccion][clave] = int(data[seccion].get(clave, 0)) + int(valor)
            _guardar_metricas(data)
            return data



def registrar_resultado_sync_db(
    db_key: str,
    tienda: str,
    scope: str,
    resumen: Dict[str, Any],
) -> Dict[str, Any]:
    """Persist database-level sync attribution for direct and global sweeps.

    Rowid ranges are stored per batch so they can be compared with
    scraper_attempts. This includes historical SQLite rows that are synced by
    the global sweep but do not belong to a scraper attempt in the current run.
    """
    clave_db = os.path.basename(str(db_key or "").strip())
    if not clave_db:
        raise ValueError("db_key es obligatorio para atribuir una sincronización.")

    alcance = str(scope or "unknown").strip().lower()
    if alcance not in {"direct", "global_sweep", "unknown"}:
        alcance = "unknown"

    campos = (
        "rows_evaluated",
        "new_unique_ean",
        "updated",
        "existing",
        "quality_rejected",
        "market_review",
        "out_of_market",
        "sync_errors",
    )
    incrementos = {
        campo: max(0, int(resumen.get(campo, 0) or 0))
        for campo in campos
    }
    rowid_start = resumen.get("rowid_start")
    rowid_end = resumen.get("rowid_end")
    rowid_start = int(rowid_start) if rowid_start is not None else None
    rowid_end = int(rowid_end) if rowid_end is not None else None
    if rowid_start is not None and rowid_end is not None and rowid_end < rowid_start:
        raise ValueError("El rango rowid de sincronización es inválido.")

    with _LOCK:
        with _bloqueo_archivo():
            data = _leer_metricas()
            por_db = data.setdefault("sync_por_db", {})
            if not isinstance(por_db, dict):
                por_db = {}
                data["sync_por_db"] = por_db

            registro = por_db.setdefault(
                clave_db,
                {"tienda": str(tienda or "").strip(), "scopes": {}, "rowid_ranges": []},
            )
            if not isinstance(registro, dict):
                registro = {"tienda": str(tienda or "").strip(), "scopes": {}, "rowid_ranges": []}
                por_db[clave_db] = registro
            if tienda:
                registro["tienda"] = str(tienda).strip()

            scopes = registro.setdefault("scopes", {})
            if not isinstance(scopes, dict):
                scopes = {}
                registro["scopes"] = scopes
            acumulado = scopes.setdefault(alcance, {campo: 0 for campo in campos})
            if not isinstance(acumulado, dict):
                acumulado = {campo: 0 for campo in campos}
                scopes[alcance] = acumulado

            for campo, valor in incrementos.items():
                acumulado[campo] = int(acumulado.get(campo, 0) or 0) + valor
            acumulado["batches"] = int(acumulado.get("batches", 0) or 0) + 1
            if rowid_start is not None:
                minimo = acumulado.get("rowid_start_min")
                acumulado["rowid_start_min"] = (
                    rowid_start if minimo is None else min(int(minimo), rowid_start)
                )
            if rowid_end is not None:
                maximo = acumulado.get("rowid_end_max")
                acumulado["rowid_end_max"] = (
                    rowid_end if maximo is None else max(int(maximo), rowid_end)
                )

            rangos = registro.setdefault("rowid_ranges", [])
            if not isinstance(rangos, list):
                rangos = []
                registro["rowid_ranges"] = rangos
            rangos.append({
                "scope": alcance,
                "rowid_start": rowid_start,
                "rowid_end": rowid_end,
                **incrementos,
            })
            if len(rangos) > 50:
                # Keep the first batches (where legacy pending rows usually sit)
                # and the latest batches, while bounding artifact growth.
                registro["rowid_ranges_truncated"] = (
                    int(registro.get("rowid_ranges_truncated", 0) or 0)
                    + len(rangos) - 50
                )
                registro["rowid_ranges"] = rangos[:10] + rangos[-40:]
            _guardar_metricas(data)
            return data


def reservar_reparacion_guardian(
    dominio: str,
    huella: str,
    max_por_tienda: int = 2,
    max_misma_huella: int = 1,
) -> bool:
    """Limita reparaciones repetidas por tienda y firma, incluso tras execv."""
    tienda = str(dominio or "__GENERAL__").strip().lower() or "__GENERAL__"
    firma = f"{tienda}:{str(huella or 'sin-huella')}"
    with _LOCK:
        with _bloqueo_archivo():
            data = _leer_metricas()
            guardian = data["guardian"]
            por_tienda = guardian.setdefault("reparaciones_por_tienda", {})
            firmas = guardian.setdefault("firmas_reparacion", {})
            cuenta_tienda = int(por_tienda.get(tienda, 0))
            cuenta_firma = int(firmas.get(firma, 0))
            if cuenta_tienda >= max(1, int(max_por_tienda)):
                return False
            if cuenta_firma >= max(1, int(max_misma_huella)):
                return False
            por_tienda[tienda] = cuenta_tienda + 1
            firmas[firma] = cuenta_firma + 1
            _guardar_metricas(data)
            return True
