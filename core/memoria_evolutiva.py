from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

from config import MEMORIA_PATRONES_FILE, PROGRESO_FILE, SENSORES_RADIOGRAFIA_FILE
def cargar_estado_cloud(clave: str):
    from core.supabase_sync import cargar_estado_cloud as _cargar
    return _cargar(clave)

def guardar_estado_cloud(clave: str, data: dict):
    from core.supabase_sync import guardar_estado_cloud as _guardar
    return _guardar(clave, data)

LOCK_ESTADO = threading.RLock()
_ULTIMA_SYNC_APRENDIZAJE = 0.0
_INTERVALO_SYNC_SEG = 45.0

DEFAULT_MEMORIA: Dict[str, Any] = {
    "version": 2,
    "total_exitos": 0,
    "plataformas": {},
    "patrones_globales": [],
    "anti_patrones": {},
    "reglas_evolutivas_globales": [],
}


def _escribir_json_atomico(ruta_local: str, data: Dict[str, Any]) -> None:
    carpeta = os.path.dirname(os.path.abspath(ruta_local))
    if carpeta:
        os.makedirs(carpeta, exist_ok=True)
    tmp_ruta = f"{ruta_local}.tmp.{os.getpid()}.{threading.get_ident()}"
    with LOCK_ESTADO:
        try:
            with open(tmp_ruta, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_ruta, ruta_local)
        except Exception:
            if os.path.exists(tmp_ruta):
                try:
                    os.remove(tmp_ruta)
                except OSError:
                    pass
            raise


def _leer_json_seguro(ruta_local: str) -> Optional[Dict[str, Any]]:
    with LOCK_ESTADO:
        if not os.path.exists(ruta_local) or os.path.getsize(ruta_local) == 0:
            return None
        try:
            with open(ruta_local, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except Exception:
            return None


def _leer_o_hidratar_json(ruta_local: str, clave_cloud: str, default_data: Dict[str, Any]) -> Dict[str, Any]:
    data = _leer_json_seguro(ruta_local)
    if data is not None:
        for k, v in default_data.items():
            if k not in data:
                data[k] = copy.deepcopy(v)
        return data

    # Si no existe, pesa 0 bytes o quedó truncado, hidratar desde Supabase (pipeline_estado)
    remoto = cargar_estado_cloud(clave_cloud)
    if isinstance(remoto, dict) and remoto:
        for k, v in default_data.items():
            if k not in remoto:
                remoto[k] = copy.deepcopy(v)
        _escribir_json_atomico(ruta_local, remoto)
        return remoto

    respaldo = copy.deepcopy(default_data)
    _escribir_json_atomico(ruta_local, respaldo)
    return respaldo


def _fusionar_memorias(local_mem: Dict[str, Any], remoto_mem: Dict[str, Any]) -> Dict[str, Any]:
    fusion = copy.deepcopy(local_mem)
    for k, v in DEFAULT_MEMORIA.items():
        fusion.setdefault(k, copy.deepcopy(v))

    if not isinstance(remoto_mem, dict):
        return fusion

    # Unir reglas evolutivas globales (incluye las reglas de marcas/categorías del Auditor)
    glob_local = fusion.setdefault("reglas_evolutivas_globales", [])
    for rg in remoto_mem.get("reglas_evolutivas_globales") or []:
        if isinstance(rg, str) and rg.strip() and rg not in glob_local:
            glob_local.append(rg)
    fusion["reglas_evolutivas_globales"] = glob_local[-25:]

    # Unir anti-patrones por plataforma y GENERAL
    anti_local = fusion.setdefault("anti_patrones", {})
    for plat, reglas in (remoto_mem.get("anti_patrones") or {}).items():
        if not isinstance(reglas, list):
            continue
        dest = anti_local.setdefault(plat, [])
        for r in reglas:
            if isinstance(r, str) and r.strip() and r not in dest:
                dest.append(r)
        anti_local[plat] = dest[-15:]

    # Unir patrones globales y éxitos por plataforma si el remoto tiene datos nuevos
    pat_local = fusion.setdefault("patrones_globales", [])
    for p in remoto_mem.get("patrones_globales") or []:
        if p not in pat_local:
            pat_local.append(p)

    plats_local = fusion.setdefault("plataformas", {})
    for plat, info in (remoto_mem.get("plataformas") or {}).items():
        if plat not in plats_local:
            plats_local[plat] = copy.deepcopy(info)

    return fusion


def sincronizar_aprendizaje_desde_cloud(forzar: bool = False) -> None:
    global _ULTIMA_SYNC_APRENDIZAJE
    ahora = time.monotonic()
    if not forzar and (ahora - _ULTIMA_SYNC_APRENDIZAJE) < _INTERVALO_SYNC_SEG:
        return
    _ULTIMA_SYNC_APRENDIZAJE = ahora

    try:
        remoto_mem = cargar_estado_cloud("memoria_patrones")
        if isinstance(remoto_mem, dict) and remoto_mem:
            local_mem = _leer_o_hidratar_json(MEMORIA_PATRONES_FILE, "memoria_patrones", DEFAULT_MEMORIA)
            fusion = _fusionar_memorias(local_mem, remoto_mem)
            if fusion != local_mem:
                _escribir_json_atomico(MEMORIA_PATRONES_FILE, fusion)
    except Exception:
        pass

    try:
        remoto_sens = cargar_estado_cloud("sensores_radiografia")
        if isinstance(remoto_sens, dict) and remoto_sens:
            local_sens = _leer_o_hidratar_json(SENSORES_RADIOGRAFIA_FILE, "sensores_radiografia", {})
            if remoto_sens != local_sens:
                combinado = copy.deepcopy(local_sens)
                combinado.update(remoto_sens)
                _escribir_json_atomico(SENSORES_RADIOGRAFIA_FILE, combinado)
    except Exception:
        pass


def cargar_progreso() -> Dict[str, Any]:
    sincronizar_aprendizaje_desde_cloud(forzar=False)
    default_prog = {"completados": [], "saltados": [], "descartados_triaje": [], "cola_ejecucion": []}
    with LOCK_ESTADO:
        return _leer_o_hidratar_json(PROGRESO_FILE, "progreso_scrapers", default_prog)


def guardar_progreso(progreso: Dict[str, Any], sync_nube: bool = True) -> None:
    with LOCK_ESTADO:
        _escribir_json_atomico(PROGRESO_FILE, progreso)
    if sync_nube:
        guardar_estado_cloud("progreso_scrapers", progreso)


def registrar_aprendizaje_evolutivo(
    plataforma: str,
    regla_preventiva: str,
    regla_global_evolucion: str = "",
    nuevos_params_basura: Optional[List[str]] = None,
) -> None:
    remoto_mem = cargar_estado_cloud("memoria_patrones")

    with LOCK_ESTADO:
        plat_key = (plataforma or "GENERAL").strip() or "GENERAL"
        data = _leer_o_hidratar_json(MEMORIA_PATRONES_FILE, "memoria_patrones", DEFAULT_MEMORIA)
        if isinstance(remoto_mem, dict) and remoto_mem:
            data = _fusionar_memorias(data, remoto_mem)

        if regla_preventiva.strip():
            lista = data.setdefault("anti_patrones", {}).setdefault(plat_key, [])
            regla_limpia = regla_preventiva.strip()[:260]
            if regla_limpia not in lista:
                lista.append(regla_limpia)
                data["anti_patrones"][plat_key] = lista[-15:]

        if regla_global_evolucion.strip():
            globales = data.setdefault("reglas_evolutivas_globales", [])
            rg = regla_global_evolucion.strip()[:280]
            if rg not in globales:
                globales.append(rg)
                data["reglas_evolutivas_globales"] = globales[-25:]

        _escribir_json_atomico(MEMORIA_PATRONES_FILE, data)

        sensores_actualizados: Optional[Dict[str, Any]] = None
        if nuevos_params_basura:
            sensores = _leer_o_hidratar_json(SENSORES_RADIOGRAFIA_FILE, "sensores_radiografia", {})
            actuales = sensores.setdefault("params_basura_globales", [])
            for p in nuevos_params_basura:
                p_clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(p)).lower()
                if p_clean and p_clean not in actuales and len(actuales) < 60:
                    actuales.append(p_clean)
            _escribir_json_atomico(SENSORES_RADIOGRAFIA_FILE, sensores)
            sensores_actualizados = sensores

    if sensores_actualizados is not None:
        guardar_estado_cloud("sensores_radiografia", sensores_actualizados)
    guardar_estado_cloud("memoria_patrones", data)


def respaldar_todos_los_estados_cloud() -> None:
    for archivo, clave in (
        (PROGRESO_FILE, "progreso_scrapers"),
        (MEMORIA_PATRONES_FILE, "memoria_patrones"),
        (SENSORES_RADIOGRAFIA_FILE, "sensores_radiografia"),
    ):
        payload = _leer_json_seguro(archivo)
        if payload is not None:
            guardar_estado_cloud(clave, payload)
