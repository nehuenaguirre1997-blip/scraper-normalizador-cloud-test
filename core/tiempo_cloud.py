from __future__ import annotations

import time
from config import EN_CLOUD, MARGEN_CIERRE_SEG, MAX_RUNTIME_MIN

_INICIO_MONOTONIC = time.monotonic()


def segundos_transcurridos() -> int:
    return int(time.monotonic() - _INICIO_MONOTONIC)


def segundos_restantes() -> int:
    if MAX_RUNTIME_MIN <= 0:
        return 999_999
    limite_seg = MAX_RUNTIME_MIN * 60
    return max(0, limite_seg - segundos_transcurridos())


def debe_iniciar_cierre_limpio() -> bool:
    if MAX_RUNTIME_MIN <= 0:
        return False
    return segundos_restantes() <= MARGEN_CIERRE_SEG


def resumen_tiempo() -> str:
    trans_m = segundos_transcurridos() // 60
    if MAX_RUNTIME_MIN <= 0:
        return f"{trans_m}m activos (sin límite)"
    rest_m = segundos_restantes() // 60
    modo = "CLOUD" if EN_CLOUD else "LOCAL"
    return f"[{modo}] {trans_m}m usados | {rest_m}m restantes (tope {MAX_RUNTIME_MIN}m)"