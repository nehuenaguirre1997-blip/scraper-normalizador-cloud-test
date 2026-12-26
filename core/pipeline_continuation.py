"""Persistencia del estado de continuidad entre ejecuciones cloud."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any


def _entero_no_negativo(valor: Any) -> int:
    try:
        return max(0, int(valor or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def actualizar_estado_generacion(
    progreso: dict[str, Any],
    pendientes: int,
    dominio_actual: str | None = None,
) -> dict[str, Any]:
    """Persiste el backlog del generador sin mezclarlo con la cola validada."""
    total = _entero_no_negativo(pendientes)
    progreso["pendientes_generacion"] = total

    dominio = str(dominio_actual or "").strip().lower()
    if dominio.startswith("www."):
        dominio = dominio[4:]

    if total > 0 and dominio:
        progreso["generacion_actual"] = dominio
    else:
        progreso.pop("generacion_actual", None)

    return progreso


def escribir_estado_continuacion(
    pendientes: int,
    motivo: str = "",
    ruta: str | None = None,
    pendientes_generacion: int = 0,
) -> dict[str, Any]:
    """Escribe el manifiesto de continuidad para cola validada y generación.

    Los dos tipos de trabajo permanecen separados en el manifiesto, pero cualquiera
    de ellos mantiene viva la auto-continuación del pipeline.
    """
    pendientes_cola = _entero_no_negativo(pendientes)
    pendientes_gen = _entero_no_negativo(pendientes_generacion)
    total_pendientes = pendientes_cola + pendientes_gen
    estado: dict[str, Any] = {
        "continuar": total_pendientes > 0,
        "pendientes": total_pendientes,
        "pendientes_cola_scrapers": pendientes_cola,
        "pendientes_generacion": pendientes_gen,
        "motivo": str(motivo or ""),
        "run_id": os.environ.get("GITHUB_RUN_ID") or None,
        "run_number": os.environ.get("GITHUB_RUN_NUMBER") or None,
        "generado_en_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    destino = os.path.abspath(
        ruta or os.environ.get("PIPELINE_CONTINUATION_FILE", "pipeline_continuation.json")
    )
    directorio = os.path.dirname(destino)
    os.makedirs(directorio, exist_ok=True)
    temporal = destino + ".tmp"
    try:
        with open(temporal, "w", encoding="utf-8") as archivo:
            json.dump(estado, archivo, ensure_ascii=False, indent=2)
        os.replace(temporal, destino)
    except Exception:
        try:
            if os.path.exists(temporal):
                os.remove(temporal)
        except OSError:
            pass
        raise

    return estado
