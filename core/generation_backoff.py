from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Set, Tuple

REGISTRY_KEY = "scrapers_generacion_bloqueadas"
BASE_COOLDOWN_SECONDS = 30 * 60
MAX_COOLDOWN_SECONDS = 12 * 60 * 60
MAX_BACKOFF_EXPONENT = 5


def _normalizar_dominio(valor: Any) -> str:
    host = str(valor or "").strip().lower()
    while host.startswith("www."):
        host = host[4:]
    return host


def _ahora_utc(valor: Optional[datetime] = None) -> datetime:
    momento = valor or datetime.now(timezone.utc)
    if momento.tzinfo is None:
        momento = momento.replace(tzinfo=timezone.utc)
    return momento.astimezone(timezone.utc)


def registrar_bloqueo_generacion(
    progreso: Dict[str, Any],
    dominio: str,
    engine_fingerprint: str,
    motivo: str = "",
    run_id: str = "",
    ahora: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Registra una pausa persistente tras agotar reintentos de generación."""
    host = _normalizar_dominio(dominio)
    fingerprint = str(engine_fingerprint or "").strip()
    if not host:
        raise ValueError("dominio es obligatorio para bloquear una generación.")
    if not fingerprint:
        raise ValueError("engine_fingerprint es obligatorio para bloquear una generación.")

    registros = progreso.setdefault(REGISTRY_KEY, {})
    if not isinstance(registros, dict):
        registros = {}
        progreso[REGISTRY_KEY] = registros

    anterior = next(
        (
            valor for clave, valor in registros.items()
            if _normalizar_dominio(clave) == host and isinstance(valor, dict)
        ),
        {},
    )
    misma_huella = str(anterior.get("engine_fingerprint") or "") == fingerprint
    try:
        fallos = max(0, int(anterior.get("fallos_consecutivos", 0))) + 1 if misma_huella else 1
    except (TypeError, ValueError):
        fallos = 1

    exponente = min(max(0, fallos - 1), MAX_BACKOFF_EXPONENT)
    cooldown = min(
        MAX_COOLDOWN_SECONDS,
        BASE_COOLDOWN_SECONDS * (2 ** exponente),
    )
    momento = _ahora_utc(ahora)
    reintentar = momento + timedelta(seconds=cooldown)

    registro = {
        "engine_fingerprint": fingerprint,
        "fallos_consecutivos": fallos,
        "bloqueado_en": momento.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "reintentar_despues": reintentar.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "cooldown_segundos": cooldown,
        "run_id": str(run_id or "").strip(),
        "motivo": str(motivo or "REINTENTOS_AGOTADOS")[:1000],
    }
    for clave in list(registros):
        if _normalizar_dominio(clave) == host:
            registros.pop(clave, None)
    registros[host] = registro
    return dict(registro)


def dominios_bloqueados_generacion(
    progreso: Dict[str, Any],
    engine_fingerprint: str,
    ahora: Optional[datetime] = None,
) -> Tuple[Set[str], bool]:
    """Devuelve los dominios aún en cooldown; libera bloqueos de otro motor."""
    fingerprint = str(engine_fingerprint or "").strip()
    registros = progreso.get(REGISTRY_KEY)
    if not isinstance(registros, dict):
        return set(), False

    momento = _ahora_utc(ahora)
    bloqueados: Set[str] = set()
    cambio = False

    for clave, registro in list(registros.items()):
        host = _normalizar_dominio(clave)
        if not host or not isinstance(registro, dict):
            registros.pop(clave, None)
            cambio = True
            continue

        huella_registro = str(registro.get("engine_fingerprint") or "").strip()
        if not fingerprint or huella_registro != fingerprint:
            registros.pop(clave, None)
            cambio = True
            continue

        retry_text = str(registro.get("reintentar_despues") or "").strip()
        try:
            retry_at = datetime.fromisoformat(retry_text.replace("Z", "+00:00"))
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            retry_at = retry_at.astimezone(timezone.utc)
        except (TypeError, ValueError):
            registros.pop(clave, None)
            cambio = True
            continue

        if retry_at > momento:
            bloqueados.add(host)

    if cambio:
        progreso[REGISTRY_KEY] = registros
    return bloqueados, cambio


def limpiar_bloqueo_generacion(progreso: Dict[str, Any], dominio: str) -> bool:
    """Limpia el backoff cuando el scraper supera la migración y se promueve."""
    host = _normalizar_dominio(dominio)
    registros = progreso.get(REGISTRY_KEY)
    if not host or not isinstance(registros, dict):
        return False

    removidos = [
        clave for clave in registros
        if _normalizar_dominio(clave) == host
    ]
    for clave in removidos:
        registros.pop(clave, None)
    return bool(removidos)
