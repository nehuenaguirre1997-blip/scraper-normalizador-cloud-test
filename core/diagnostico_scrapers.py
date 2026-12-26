from __future__ import annotations

import glob
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict

from config import OUT_DIR
from core.metricas_corrida import RUN_ID, obtener_metricas_corrida


def _contar_db(ruta: str) -> Dict[str, Any]:
    resultado: Dict[str, Any] = {
        "archivo": os.path.basename(ruta),
        "existe": os.path.exists(ruta),
        "productos": 0,
        "urls_visitadas": 0,
        # Compatibilidad histórica: esto cuenta filas procesadas por el sync,
        # no equivale a productos insertados en la tabla principal remota.
        "filas_clasificadas_sync": None,
        "pendientes_clasificacion_sync": None,
        "catalogo": {
            "nuevos_confirmados": 0,
            "actualizados_confirmados": 0,
            "ya_existentes": 0,
            "confirmados": 0,
            "rechazados_calidad": 0,
            "revision_mercado": 0,
            "fuera_mercado": 0,
            "errores_sync": 0,
            "legacy_sin_detalle": 0,
            "sin_auditoria": 0,
        },
        "observaciones": {
            "sincronizadas": 0,
            "pendientes": 0,
            "revision": 0,
            "rechazadas_calidad": 0,
        },
        "ultima_escritura_segundos": None,
        "error": "",
    }
    if not resultado["existe"]:
        return resultado

    conn = None
    try:
        resultado["ultima_escritura_segundos"] = max(
            0, int(datetime.now().timestamp() - os.path.getmtime(ruta))
        )
        uri = "file:" + os.path.abspath(ruta) + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        tablas = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }

        if "productos" in tablas:
            resultado["productos"] = int(
                conn.execute("SELECT COUNT(*) FROM productos").fetchone()[0]
            )
            columnas = {
                row[1] for row in conn.execute("PRAGMA table_info(productos)").fetchall()
            }
            if "sincronizado_supabase" in columnas:
                resultado["filas_clasificadas_sync"] = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM productos WHERE COALESCE(sincronizado_supabase, 0) = 1"
                    ).fetchone()[0]
                )
                resultado["pendientes_clasificacion_sync"] = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM productos WHERE COALESCE(sincronizado_supabase, 0) = 0"
                    ).fetchone()[0]
                )

        if "auditoria_productos_sync" in tablas:
            estados = conn.execute(
                """
                SELECT estado_catalogo, COUNT(*)
                FROM auditoria_productos_sync
                GROUP BY estado_catalogo
                """
            ).fetchall()
            por_estado = {str(estado): int(cantidad) for estado, cantidad in estados}
            catalogo = resultado["catalogo"]
            catalogo["nuevos_confirmados"] = por_estado.get("NUEVO", 0)
            catalogo["actualizados_confirmados"] = por_estado.get("ACTUALIZADO", 0)
            catalogo["ya_existentes"] = por_estado.get("EXISTENTE", 0)
            catalogo["confirmados"] = sum(
                catalogo[k] for k in (
                    "nuevos_confirmados", "actualizados_confirmados", "ya_existentes"
                )
            )
            catalogo["rechazados_calidad"] = por_estado.get("RECHAZADO_CALIDAD", 0)
            catalogo["revision_mercado"] = por_estado.get("REVISION_MERCADO", 0)
            catalogo["fuera_mercado"] = por_estado.get("FUERA_MERCADO", 0)
            catalogo["errores_sync"] = por_estado.get("ERROR_SYNC", 0)
            catalogo["legacy_sin_detalle"] = por_estado.get("LEGACY_PROCESADO_SIN_DETALLE", 0)
            total_auditado = int(conn.execute(
                "SELECT COUNT(*) FROM auditoria_productos_sync"
            ).fetchone()[0])
            catalogo["sin_auditoria"] = max(0, resultado["productos"] - total_auditado)
            if "sincronizado_supabase" in columnas:
                legacy_no_auditadas = int(conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM productos p
                    LEFT JOIN auditoria_productos_sync a ON a.rowid_producto = p.rowid
                    WHERE COALESCE(p.sincronizado_supabase, 0) = 1
                      AND a.rowid_producto IS NULL
                    """
                ).fetchone()[0])
                catalogo["legacy_sin_detalle"] += legacy_no_auditadas
        else:
            resultado["catalogo"]["sin_auditoria"] = resultado["productos"]
            resultado["catalogo"]["legacy_sin_detalle"] = int(
                resultado["filas_clasificadas_sync"] or 0
            )

        if "observaciones_mercado_pendientes" in tablas:
            estados_obs = conn.execute(
                """
                SELECT estado, COUNT(*)
                FROM observaciones_mercado_pendientes
                GROUP BY estado
                """
            ).fetchall()
            por_estado_obs = {str(estado): int(cantidad) for estado, cantidad in estados_obs}
            resultado["observaciones"] = {
                "sincronizadas": por_estado_obs.get("SINCRONIZADA", 0),
                "pendientes": por_estado_obs.get("PENDIENTE", 0),
                "revision": sum(
                    por_estado_obs.get(k, 0) for k in ("REVISION", "REVISION_GEMINI")
                ),
                "rechazadas_calidad": sum(
                    por_estado_obs.get(k, 0)
                    for k in ("RECHAZADO_CALIDAD", "RECHAZADO_CALIDAD_GEMINI")
                ),
            }

        if "urls_visitadas" in tablas:
            resultado["urls_visitadas"] = int(
                conn.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0]
            )
    except Exception as exc:
        resultado["error"] = f"{type(exc).__name__}: {str(exc)[:220]}"
    finally:
        if conn is not None:
            conn.close()
    return resultado


def generar_diagnostico_scrapers(directorio: str | None = None) -> Dict[str, Any]:
    """Genera snapshot agregado de extracción, catálogo y observaciones."""
    carpeta = directorio or OUT_DIR
    bases = sorted(glob.glob(os.path.join(carpeta, "datos_*.db")))
    detalles = [_contar_db(ruta) for ruta in bases]

    campos_catalogo = (
        "nuevos_confirmados",
        "actualizados_confirmados",
        "ya_existentes",
        "confirmados",
        "rechazados_calidad",
        "revision_mercado",
        "fuera_mercado",
        "errores_sync",
        "legacy_sin_detalle",
        "sin_auditoria",
    )
    campos_observaciones = (
        "sincronizadas", "pendientes", "revision", "rechazadas_calidad"
    )
    filas_clasificadas = sum(
        int(item["filas_clasificadas_sync"] or 0)
        for item in detalles if item["filas_clasificadas_sync"] is not None
    )
    pendientes_clasificacion = sum(
        int(item["pendientes_clasificacion_sync"] or 0)
        for item in detalles if item["pendientes_clasificacion_sync"] is not None
    )

    resumen = {
        "run_id": RUN_ID,
        "generado_en": datetime.now(timezone.utc).isoformat(),
        "bases_detectadas": len(detalles),
        "bases_con_productos": sum(1 for item in detalles if item["productos"] > 0),
        "productos_locales": sum(int(item["productos"]) for item in detalles),
        "urls_visitadas": sum(int(item["urls_visitadas"]) for item in detalles),
        "filas_clasificadas_sync": filas_clasificadas,
        "filas_pendientes_clasificacion_sync": pendientes_clasificacion,
        "catalogo": {
            campo: sum(int(item["catalogo"][campo]) for item in detalles)
            for campo in campos_catalogo
        },
        "observaciones": {
            campo: sum(int(item["observaciones"][campo]) for item in detalles)
            for campo in campos_observaciones
        },
        "metricas_corrida": obtener_metricas_corrida(),
        "bases_con_error_lectura": sum(1 for item in detalles if item["error"]),
        "bases": detalles,
    }
    # Keep legacy field for external consumers, but document its narrower meaning.
    resumen["productos_pendientes_supabase"] = pendientes_clasificacion
    resumen["observaciones_pendientes_supabase"] = resumen["observaciones"]["pendientes"]

    seguro = "".join(c if c.isalnum() or c in "._-" else "_" for c in RUN_ID)
    destino = os.path.join(carpeta, f"diagnostico_scrapers_{seguro}.json")
    temporal = destino + ".tmp"
    os.makedirs(carpeta, exist_ok=True)
    try:
        with open(temporal, "w", encoding="utf-8") as f:
            json.dump(resumen, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporal, destino)
    finally:
        if os.path.exists(temporal):
            try:
                os.remove(temporal)
            except OSError:
                pass
    return resumen
