from __future__ import annotations

import copy
import json
import os
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse

from config import REPORTE_FILE, VTEX_ARCHIVE_FILE
from core.memoria_evolutiva import cargar_progreso, guardar_progreso
from core.procesos import quitar_www
from core.supabase_sync import cargar_estado_cloud, guardar_estado_cloud

RUBROS_ALTO_VALOR = (
    "super", "almacen", "farmacia", "perfumeria", "ferreteria", "mayorista",
    "bebida", "mercado", "corralon", "dietetica", "pet", "mascota", "limpieza",
    "bazar", "kiosco", "vinoteca", "distribuidora", "hogar", "electro",
)

DOMINIOS_BLOQUEADOS_TRIAJE = (
    "blog.", "foro.", "noticias.", ".gob.", ".edu.", "mercadolibre.", "amazon.",
    "ebay.", "walmart.", "target.", "costco.", "pricesmart.", "sneakerdistrict.",
    "brickowl.", "stockx.", "goat.", "farfetch.", "ssense.", "asos.", "zalando.",
)

TLDS_EXTRANJEROS_EXCLUIR = (
    ".mx", ".cl", ".co", ".pe", ".uy", ".br", ".es", ".uk", ".de", ".fr",
    ".it", ".nl", ".se", ".ca", ".au", ".jp", ".cn", ".in", ".eu",
)


def cargar_datos_entrada() -> Dict[str, Any]:
    candidatos = [
        "urls_con_ean_verificado.json",
        os.path.join("..", "GEMINI DETECTOR VTEX", "urls_con_ean_verificado.json"),
    ]
    for ruta in candidatos:
        if os.path.exists(ruta):
            with open(ruta, "r", encoding="utf-8") as f:
                return json.load(f)

    remoto = cargar_estado_cloud("urls_con_ean_verificado")
    if remoto:
        with open("urls_con_ean_verificado.json", "w", encoding="utf-8") as f:
            json.dump(remoto, f, ensure_ascii=False)
        return remoto

    raise FileNotFoundError("No se encontró 'urls_con_ean_verificado.json' ni local ni en Supabase.")


def _guardar_json_atomico(ruta: str, payload: Dict[str, Any]) -> None:
    carpeta = os.path.dirname(os.path.abspath(ruta))
    os.makedirs(carpeta, exist_ok=True)
    temporal = ruta + ".tmp"
    with open(temporal, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporal, ruta)


def normalizar_tiendas_entrada(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Separa VTEX del flujo ejecutable y conserva el material original para análisis.
    El archivo de archivo VTEX nunca se consulta como entrada del scraper.
    """
    agrupadas: Dict[str, Dict[str, Any]] = {}
    vtex_tiendas: List[Dict[str, Any]] = []
    vtex_registros: List[Dict[str, Any]] = []

    def es_vtex(item: Dict[str, Any]) -> bool:
        return str(item.get("plataforma", "")).strip().upper() == "VTEX"

    for t in data.get("tiendas_agrupadas", []):
        if not isinstance(t, dict):
            continue
        if es_vtex(t):
            vtex_tiendas.append(copy.deepcopy(t))
            continue
        dom = quitar_www(str(t.get("dominio") or ""))
        if not dom:
            continue
        bucket = agrupadas.setdefault(
            dom,
            {"dominio": dom, "plataforma": t.get("plataforma", "Desconocida"), "urls_muestra": []},
        )
        existentes = {m.get("url") for m in bucket["urls_muestra"]}
        for m in t.get("urls_muestra", []):
            if isinstance(m, dict) and m.get("url") and m["url"] not in existentes:
                bucket["urls_muestra"].append(copy.deepcopy(m))
                existentes.add(m["url"])

    for key_lista in ("urls", "resultados", "items"):
        if not isinstance(data.get(key_lista), list):
            continue
        for item in data[key_lista]:
            if not isinstance(item, dict):
                continue
            if es_vtex(item):
                vtex_registros.append({"origen": key_lista, "registro": copy.deepcopy(item)})
                continue
            u = str(item.get("url") or "").strip()
            ean = str(item.get("ean") or "").strip()
            if not u or not ean:
                continue
            dom = quitar_www(urlparse(u).netloc)
            if not dom:
                continue
            bucket = agrupadas.setdefault(
                dom,
                {"dominio": dom, "plataforma": item.get("plataforma", "Desconocida"), "urls_muestra": []},
            )
            if u not in {m.get("url") for m in bucket["urls_muestra"]}:
                bucket["urls_muestra"].append({
                    "url": u,
                    "ean": ean,
                    "producto": item.get("producto", item.get("nombre", "")),
                    "rubro": item.get("rubro", ""),
                    "ubicacion_ean": item.get("ubicacion_ean", []),
                })

    # Se sobrescribe de forma atómica en cada triaje para que el archivo no acumule
    # datos obsoletos. No se importa ni se utiliza después como input operativo.
    archivo_vtex = {
        "schema_version": 1,
        "uso": "solo_analisis_usuario",
        "usable_en_scraping": False,
        "advertencia": "Archivo de consulta. No cargar como entrada del pipeline NO-VTEX.",
        "tiendas_agrupadas": vtex_tiendas,
        "registros": vtex_registros,
        "total_tiendas": len(vtex_tiendas),
        "total_registros": len(vtex_registros),
    }
    _guardar_json_atomico(VTEX_ARCHIVE_FILE, archivo_vtex)
    # Persistencia remota para análisis posterior; nunca se carga como input operativo.
    guardar_estado_cloud("urls_vtex_analisis", archivo_vtex)
    if vtex_tiendas or vtex_registros:
        print(
            f"[VTEX ARCHIVO] Conservadas {len(vtex_tiendas)} tiendas y "
            f"{len(vtex_registros)} registros en {VTEX_ARCHIVE_FILE}; excluidos del scraping.",
            flush=True,
        )

    return list(agrupadas.values())

def calcular_score_conveniencia(tienda: Dict[str, Any], memoria: Dict[str, Any]) -> Tuple[int, str]:
    dom = tienda["dominio"].lower()
    plat = str(tienda.get("plataforma") or "Desconocida").strip()
    muestras = tienda.get("urls_muestra") or []
    score = 0
    razones: List[str] = []

    if any(bad in dom for bad in DOMINIOS_BLOQUEADOS_TRIAJE) or dom.endswith(TLDS_EXTRANJEROS_EXCLUIR):
        return -100, "dominio bloqueado o extranjero"

    es_ar = dom.endswith(".ar")
    if es_ar:
        score += 20
        razones.append("dominio .ar")

    n_muestras = len(muestras)
    score += min(45, n_muestras * 9)
    razones.append(f"{n_muestras} muestras EAN")

    exitos_plat = int(memoria.get("plataformas", {}).get(plat, {}).get("exitos", 0))
    if exitos_plat > 0:
        score += min(35, 15 + exitos_plat * 3)
        razones.append(f"{plat} ({exitos_plat} éxitos)")
    elif plat in ("WooCommerce", "PrestaShop", "Tienda Nube", "Magento", "Shopify"):
        score += 20
        razones.append(plat)

    texto_rubro = " ".join(
        [dom] + [f"{m.get('rubro', '')} {m.get('producto', '')}" for m in muestras[:4]]
    ).lower()
    if any(r in texto_rubro for r in RUBROS_ALTO_VALOR):
        score += 25
        razones.append("rubro prioritario")
    elif not es_ar:
        # Si es .com sin rubro local reconocible, se descarta para no meter tiendas extranjeras
        return -50, ".com sin rubro local"

    return score, ", ".join(razones)


def obtener_pendientes_ordenadas(
    todas_tiendas: List[Dict[str, Any]],
    memoria: Dict[str, Any],
) -> List[Tuple[int, str, Dict[str, Any]]]:
    progreso = cargar_progreso()
    ya_procesadas = (
        set(progreso.get("completados", []))
        | set(progreso.get("saltados", []))
        | set(progreso.get("descartados_triaje", []))
    )

    evaluadas: List[Tuple[int, str, Dict[str, Any]]] = []
    cambio_prog = False

    for t in todas_tiendas:
        if t["dominio"] in ya_procesadas:
            continue
        sc, motivo = calcular_score_conveniencia(t, memoria)
        if sc < 0:
            progreso.setdefault("descartados_triaje", []).append(t["dominio"])
            cambio_prog = True
            continue
        evaluadas.append((sc, motivo, t))

    if cambio_prog:
        guardar_progreso(progreso, sync_nube=True)

    evaluadas.sort(key=lambda x: x[0], reverse=True)
    return evaluadas


def cargar_reporte() -> List[Dict[str, Any]]:
    if os.path.exists(REPORTE_FILE):
        try:
            with open(REPORTE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def guardar_reporte(reporte: List[Dict[str, Any]]) -> None:
    with open(REPORTE_FILE, "w", encoding="utf-8") as f:
        json.dump(reporte, f, ensure_ascii=False, indent=2)
