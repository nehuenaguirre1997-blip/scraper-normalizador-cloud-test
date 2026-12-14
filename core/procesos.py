from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Dict

from config import MAX_PROCESOS_SIMULTANEOS, OUT_DIR, PROGRESO_FILE, REPORTE_FILE
from core.memoria_evolutiva import cargar_progreso, guardar_progreso

_LOCK_PROC = threading.Lock()
_PROCESOS_HIJOS: Dict[str, subprocess.Popen] = {}


def quitar_www(dominio: str) -> str:
    d = str(dominio or "").strip().lower()
    return d[4:] if d.startswith("www.") else d


def slug_dominio(dominio: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", quitar_www(dominio)).strip("_")


def construir_mapa_slug_a_dominio() -> Dict[str, str]:
    mapa: Dict[str, str] = {}
    for archivo in (PROGRESO_FILE, REPORTE_FILE, "urls_con_ean_verificado.json"):
        if not os.path.exists(archivo):
            continue
        try:
            with open(archivo, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for dom in data.get("completados", []) + data.get("cola_ejecucion", []):
                    d_clean = quitar_www(dom)
                    if d_clean:
                        mapa[slug_dominio(d_clean)] = d_clean
                for t in data.get("tiendas_agrupadas", []):
                    d_clean = quitar_www(t.get("dominio", ""))
                    if d_clean:
                        mapa[slug_dominio(d_clean)] = d_clean
        except Exception:
            continue
    return mapa


def obtener_scrapers_activos() -> Dict[str, int]:
    """Devuelve {dominio: pid} de los scrapers hijos vivos, purgando los ya terminados."""
    activos: Dict[str, int] = {}
    with _LOCK_PROC:
        terminados = []
        for dom, proc in _PROCESOS_HIJOS.items():
            if proc.poll() is None:
                activos[dom] = int(proc.pid)
            else:
                terminados.append(dom)
        for dom in terminados:
            _PROCESOS_HIJOS.pop(dom, None)
    return activos


def detener_scraper_dominio(dominio: str) -> None:
    dom_clean = quitar_www(dominio)
    with _LOCK_PROC:
        proc = _PROCESOS_HIJOS.pop(dom_clean, None)
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=4)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def detener_todos_los_scrapers() -> int:
    activos = list(obtener_scrapers_activos().keys())
    for dom in activos:
        detener_scraper_dominio(dom)
    return len(activos)


def lanzar_scraper_dominio(dominio: str, respetar_tope: bool = True) -> bool:
    dom_clean = quitar_www(dominio)
    activos = obtener_scrapers_activos()
    if dom_clean in activos:
        return True

    if respetar_tope and len(activos) >= MAX_PROCESOS_SIMULTANEOS:
        prog = cargar_progreso()
        cola = prog.setdefault("cola_ejecucion", [])
        if dom_clean not in {quitar_www(d) for d in cola}:
            cola.append(dom_clean)
            guardar_progreso(prog, sync_nube=False)
        return False

    slug = slug_dominio(dom_clean)
    out_abs = os.path.abspath(OUT_DIR)
    os.makedirs(out_abs, exist_ok=True)
    ruta_py = os.path.join(out_abs, f"scraper_{slug}.py")
    final_db = os.path.join(out_abs, f"datos_{slug}.db")
    log_file = os.path.join(out_abs, f"log_{slug}.txt")

    if not os.path.exists(ruta_py):
        return False

    env_sub = os.environ.copy()
    env_sub["PYTHONIOENCODING"] = "utf-8"

    with _LOCK_PROC:
        if dom_clean in _PROCESOS_HIJOS and _PROCESOS_HIJOS[dom_clean].poll() is None:
            return True
        if respetar_tope and len(_PROCESOS_HIJOS) >= MAX_PROCESOS_SIMULTANEOS:
            return False

        f_log = open(log_file, "a", encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, "-u", ruta_py, "--db", final_db],
            cwd=out_abs,
            stdout=f_log,
            stderr=subprocess.STDOUT,
            env=env_sub,
            start_new_session=True,
        )
        _PROCESOS_HIJOS[dom_clean] = proc
        time.sleep(0.4)
        return True


def gestionar_cola_slots() -> Dict[str, int]:
    activos = obtener_scrapers_activos()
    prog = cargar_progreso()
    cola = prog.get("cola_ejecucion", [])
    if not cola or len(activos) >= MAX_PROCESOS_SIMULTANEOS:
        return activos

    pendientes: list[str] = []
    cambio = False
    for dom in cola:
        dom_clean = quitar_www(dom)
        if dom_clean in activos:
            cambio = True
            continue
        if len(activos) < MAX_PROCESOS_SIMULTANEOS:
            if lanzar_scraper_dominio(dom_clean, respetar_tope=True):
                activos[dom_clean] = -1
                cambio = True
        else:
            pendientes.append(dom_clean)

    if cambio:
        prog["cola_ejecucion"] = pendientes
        guardar_progreso(prog, sync_nube=False)

    return activos