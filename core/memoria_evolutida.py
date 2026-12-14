from __future__ import annotations

import json
import os
import re
import threading
from typing import Any, Dict, List, Optional

from config import MEMORIA_PATRONES_FILE, PROGRESO_FILE, SENSORES_RADIOGRAFIA_FILE
from core.supabase_sync import cargar_estado_cloud, guardar_estado_cloud

LOCK_ESTADO = threading.Lock()


def _leer_o_hidratar_json(ruta_local: str, clave_cloud: str, default_data: Dict[str, Any]) -> Dict[str, Any]:
    if not os.path.exists(ruta_local):
        remoto = cargar_estado_cloud(clave_cloud)
        if remoto:
            with open(ruta_local, "w", encoding="utf-8") as f:
                json.dump(remoto, f, ensure_ascii=False, indent=2)
            return remoto
        with open(ruta_local, "w", encoding="utf-8") as f:
            json.dump(default_data, f, ensure_ascii=False, indent=2)
        return dict(default_data)

    with open(ruta_local, "r", encoding="utf-8") as f:
        data = json.load(f)
    for k, v in default_data.items():
        if k not in data:
            data[k] = v
    return data


def cargar_progreso() -> Dict[str, Any]:
    default_prog = {"completados": [], "saltados": [], "descartados_triaje": [], "cola_ejecucion": []}
    with LOCK_ESTADO:
        return _leer_o_hidratar_json(PROGRESO_FILE, "progreso_scrapers", default_prog)


def guardar_progreso(progreso: Dict[str, Any], sync_nube: bool = True) -> None:
    with LOCK_ESTADO:
        with open(PROGRESO_FILE, "w", encoding="utf-8") as f:
            json.dump(progreso, f, ensure_ascii=False, indent=2)
    if sync_nube:
        guardar_estado_cloud("progreso_scrapers", progreso)


def registrar_aprendizaje_evolutivo(
    plataforma: str,
    regla_preventiva: str,
    regla_global_evolucion: str = "",
    nuevos_params_basura: Optional[List[str]] = None,
) -> None:
    default_mem: Dict[str, Any] = {
        "version": 2,
        "total_exitos": 0,
        "plataformas": {},
        "patrones_globales": [],
        "anti_patrones": {},
        "reglas_evolutivas_globales": [],
    }
    with LOCK_ESTADO:
        plat_key = (plataforma or "GENERAL").strip() or "GENERAL"
        data = _leer_o_hidratar_json(MEMORIA_PATRONES_FILE, "memoria_patrones", default_mem)

        if regla_preventiva.strip():
            lista = data.setdefault("anti_patrones", {}).setdefault(plat_key, [])
            regla_limpia = regla_preventiva.strip()[:260]
            if regla_limpia not in lista:
                lista.append(regla_limpia)
                data["anti_patrones"][plat_key] = lista[-12:]

        if regla_global_evolucion.strip():
            globales = data.setdefault("reglas_evolutivas_globales", [])
            rg = regla_global_evolucion.strip()[:280]
            if rg not in globales:
                globales.append(rg)
                data["reglas_evolutivas_globales"] = globales[-20:]

        with open(MEMORIA_PATRONES_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

        if nuevos_params_basura and os.path.exists(SENSORES_RADIOGRAFIA_FILE):
            with open(SENSORES_RADIOGRAFIA_FILE, "r", encoding="utf-8") as f:
                sensores = json.load(f)
            actuales = sensores.setdefault("params_basura_globales", [])
            for p in nuevos_params_basura:
                p_clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(p)).lower()
                if p_clean and p_clean not in actuales and len(actuales) < 60:
                    actuales.append(p_clean)
            with open(SENSORES_RADIOGRAFIA_FILE, "w", encoding="utf-8") as f:
                json.dump(sensores, f, ensure_ascii=False, indent=2)
            guardar_estado_cloud("sensores_radiografia", sensores)

    guardar_estado_cloud("memoria_patrones", data)


def respaldar_todos_los_estados_cloud() -> None:
    for archivo, clave in (
        (PROGRESO_FILE, "progreso_scrapers"),
        (MEMORIA_PATRONES_FILE, "memoria_patrones"),
        (SENSORES_RADIOGRAFIA_FILE, "sensores_radiografia"),
    ):
        if os.path.exists(archivo):
            try:
                with open(archivo, "r", encoding="utf-8") as f:
                    guardar_estado_cloud(clave, json.load(f))
            except Exception:
                pass