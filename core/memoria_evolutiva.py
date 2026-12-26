from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from config import MEMORIA_PATRONES_FILE, PROGRESO_FILE, SENSORES_RADIOGRAFIA_FILE
from core.supabase_sync import cargar_estado_cloud, guardar_estado_cloud

LOCK_ESTADO = threading.RLock()
_ULTIMA_SYNC_APRENDIZAJE = 0.0
_INTERVALO_SYNC_SEG = 45.0
_ULTIMO_ERROR_SYNC_LOG: Dict[str, float] = {}

# A quarantine is tied to this shared engine fingerprint, not to an individual
# scraper patch. A changed fingerprint allows a small, controlled revalidation.
ARCHIVOS_FINGERPRINT_MOTOR = (
    "generador/sintetizador.py",
    "generador/validador.py",
    "generador/radiografia.py",
    "generador/triaje.py",
    "core/scraper_runner.py",
    "core/scraper_url_policy.py",
    "core/crawler_queue.py",
    "core/scraper_telemetria.py",
    "core/validacion_producto.py",
    "core/mercados.py",
    "core/procesos.py",
    "core/memoria_evolutiva.py",
    "core/supabase_sync.py",
    "supervisor/auditor_vivo.py",
    "supervisor/reparador.py",
    "supervisor_guardian.py",
)
ANTIGUEDAD_CUARENTENA_LEGACY_HORAS = 24
MAX_HISTORIAL_CUARENTENA = 1000


def calcular_fingerprint_motor_scrapers(
    root_dir: Optional[str] = None,
    archivos: Optional[List[str]] = None,
) -> str:
    """Fingerprint reproducible de los componentes compartidos del scraper."""
    raiz = os.path.abspath(
        root_dir or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    digest = hashlib.sha256()
    digest.update(b"scraper-engine-fingerprint-v1")
    digest.update(bytes((0,)))
    for relativo in (archivos if archivos is not None else ARCHIVOS_FINGERPRINT_MOTOR):
        ruta_relativa = str(relativo).replace(chr(92), "/").lstrip("./")
        digest.update(ruta_relativa.encode("utf-8"))
        digest.update(bytes((0,)))
        ruta = os.path.join(raiz, *ruta_relativa.split("/"))
        try:
            with open(ruta, "rb") as archivo:
                contenido = archivo.read()
            digest.update(b"present")
            digest.update(bytes((0,)))
            digest.update(len(contenido).to_bytes(8, "big"))
            digest.update(contenido)
        except OSError:
            digest.update(b"missing")
            digest.update(bytes((0,)))
        digest.update(bytes((0,)))
    return f"sha256:{digest.hexdigest()}"


def motivo_revalidacion_cuarentena(
    registro: Optional[Dict[str, Any]],
    fingerprint_actual: str,
    ahora: Optional[datetime] = None,
    antiguedad_legacy_horas: int = ANTIGUEDAD_CUARENTENA_LEGACY_HORAS,
) -> Optional[str]:
    """Decide si una cuarentena puede revalidarse tras un cambio compartido."""
    if not isinstance(registro, dict) or not fingerprint_actual:
        return None

    fingerprint_anterior = str(registro.get("engine_fingerprint") or "").strip()
    if fingerprint_anterior:
        if fingerprint_anterior != fingerprint_actual:
            return "MOTOR_COMPARTIDO_ACTUALIZADO"
        return None

    # Quarantine records created before fingerprinting are migrated once,
    # but only after a minimum age to avoid immediately retrying fresh failures.
    actualizado = str(registro.get("actualizado_en") or "").strip()
    if not actualizado:
        return None
    try:
        fecha = datetime.fromisoformat(actualizado.replace("Z", "+00:00"))
        if fecha.tzinfo is None:
            fecha = fecha.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None

    ahora = ahora or datetime.now(timezone.utc)
    if ahora.tzinfo is None:
        ahora = ahora.replace(tzinfo=timezone.utc)
    if ahora - fecha.astimezone(timezone.utc) >= timedelta(
        hours=max(1, int(antiguedad_legacy_horas))
    ):
        return "CUARENTENA_LEGACY_REVALIDADA_POR_ANTIGUEDAD"
    return None


def registrar_revalidacion_scraper_cuarentena(
    progreso: Dict[str, Any],
    dominio: str,
    fingerprint_actual: str,
    motivo: str,
) -> Optional[Dict[str, Any]]:
    """Mueve una cuarentena al historial y reinicia solo los contadores de rescate."""
    host = str(dominio or "").strip().lower().removeprefix("www.")
    if not host:
        return None

    cuarentena = progreso.setdefault("scrapers_cuarentena", {})
    if not isinstance(cuarentena, dict):
        return None
    clave = next(
        (k for k in cuarentena if str(k).strip().lower().removeprefix("www.") == host),
        None,
    )
    if clave is None:
        return None

    registro = cuarentena.pop(clave)
    ahora = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    historico = dict(registro) if isinstance(registro, dict) else {"registro_original": registro}
    historico.update({
        "dominio": host,
        "revalidado_en": ahora,
        "motivo_revalidacion": str(motivo or ""),
        "fingerprint_anterior": (
            str(registro.get("engine_fingerprint") or "")
            if isinstance(registro, dict) else ""
        ),
        "fingerprint_actual": fingerprint_actual,
    })
    historial = progreso.setdefault("scrapers_cuarentena_historial", [])
    if not isinstance(historial, list):
        historial = []
    historial.append(historico)
    progreso["scrapers_cuarentena_historial"] = historial[-MAX_HISTORIAL_CUARENTENA:]

    reparaciones = progreso.setdefault("scrapers_reparaciones", {})
    if not isinstance(reparaciones, dict):
        reparaciones = {}
        progreso["scrapers_reparaciones"] = reparaciones
    reparacion = reparaciones.setdefault(host, {})
    reparacion["fallos_consecutivos"] = 0
    reparacion["cuarentena_recomendada"] = False
    reparacion["pendiente_verificacion"] = False
    reparacion["revalidacion_motor_fingerprint"] = fingerprint_actual
    reparacion["revalidacion_motor_en"] = ahora
    reparacion["ultimo_resultado"] = "REVALIDACION_MOTOR"
    return historico


DEFAULT_MEMORIA: Dict[str, Any] = {
    "version": 4,
    # Historical count: earlier versions incremented this after only a smoke test.
    "total_exitos": 0,
    "legacy_total_exitos_smoke": 0,
    # Only COMPLETE production attempts with known quality and useful outcomes
    # increment this counter.
    "total_exitos_confirmados": 0,
    "plataformas": {},
    "patrones_globales": [],
    "anti_patrones": {},
    "reglas_evolutivas_globales": [],
    "errores_recurrentes": [],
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
    """Fusiona memoria sin perder aprendizajes por plataforma ni duplicar contadores."""
    fusion = copy.deepcopy(local_mem)
    for k, v in DEFAULT_MEMORIA.items():
        fusion.setdefault(k, copy.deepcopy(v))
    if not isinstance(remoto_mem, dict):
        return fusion

    for regla in remoto_mem.get("reglas_evolutivas_globales") or []:
        if isinstance(regla, str) and regla.strip() and regla not in fusion["reglas_evolutivas_globales"]:
            fusion["reglas_evolutivas_globales"].append(regla)
    fusion["reglas_evolutivas_globales"] = fusion["reglas_evolutivas_globales"][-40:]

    anti_local = fusion.setdefault("anti_patrones", {})
    for plat, reglas in (remoto_mem.get("anti_patrones") or {}).items():
        if not isinstance(reglas, list):
            continue
        dest = anti_local.setdefault(plat, [])
        for regla in reglas:
            if isinstance(regla, str) and regla.strip() and regla not in dest:
                dest.append(regla)
        anti_local[plat] = dest[-25:]

    patrones_globales = fusion.setdefault("patrones_globales", [])
    for patron in remoto_mem.get("patrones_globales") or []:
        if patron not in patrones_globales:
            patrones_globales.append(copy.deepcopy(patron))
    fusion["patrones_globales"] = patrones_globales[-40:]

    plataformas = fusion.setdefault("plataformas", {})
    for plat, remoto in (remoto_mem.get("plataformas") or {}).items():
        if not isinstance(remoto, dict):
            continue
        local = plataformas.setdefault(
            plat, {"exitos": 0, "exitos_confirmados": 0, "patrones": []}
        )
        # 'exitos' is retained as historical smoke-test data. New prioritization
        # and generation learning must use only production-confirmed outcomes.
        local["exitos"] = max(int(local.get("exitos", 0)), int(remoto.get("exitos", 0)))
        local["exitos_confirmados"] = max(
            int(local.get("exitos_confirmados", 0)),
            int(remoto.get("exitos_confirmados", 0)),
        )
        mapa = {}
        for patron in (local.get("patrones") or []) + (remoto.get("patrones") or []):
            if not isinstance(patron, dict):
                continue
            attempt_id = str(patron.get("attempt_id") or "")
            candidate_id = str(patron.get("candidate_id") or "")
            clave = (
                ("attempt", attempt_id) if attempt_id
                else ("candidate", candidate_id) if candidate_id
                else (
                    "legacy",
                    str(patron.get("dominio_origen", "")),
                    str(patron.get("fecha", "")),
                    str(patron.get("estrategia", "")),
                )
            )
            previo = mapa.get(clave)
            if previo is None or (
                float(patron.get("score", 0) or 0),
                str(patron.get("fecha", "")),
                str(patron.get("attempt_id") or ""),
            ) > (
                float(previo.get("score", 0) or 0),
                str(previo.get("fecha", "")),
                str(previo.get("attempt_id") or ""),
            ):
                mapa[clave] = copy.deepcopy(patron)
        local["patrones"] = sorted(
            mapa.values(),
            key=lambda p: (
                float(p.get("score", 0) or 0),
                str(p.get("fecha", "")),
                str(p.get("attempt_id") or ""),
            ),
            reverse=True,
        )[:8]

    errores = fusion.setdefault("errores_recurrentes", [])
    indice = {
        (str(x.get("plataforma", "GENERAL")), str(x.get("error_key", "OTHER"))): x
        for x in errores if isinstance(x, dict)
    }
    for item in remoto_mem.get("errores_recurrentes") or []:
        if not isinstance(item, dict):
            continue
        clave = (str(item.get("plataforma", "GENERAL")), str(item.get("error_key", "OTHER")))
        previo = indice.get(clave)
        if previo is None:
            indice[clave] = copy.deepcopy(item)
        else:
            mas_nuevo = item if str(item.get("ultima_vez", "")) > str(previo.get("ultima_vez", "")) else previo
            combinado = copy.deepcopy(mas_nuevo)
            combinado["veces"] = max(int(item.get("veces", 0)), int(previo.get("veces", 0)))
            indice[clave] = combinado
    fusion["errores_recurrentes"] = sorted(
        indice.values(), key=lambda x: str(x.get("ultima_vez", "")), reverse=True
    )[:40]
    fusion["total_exitos"] = max(
        int(fusion.get("total_exitos", 0)),
        int(remoto_mem.get("total_exitos", 0)),
    )
    fusion["total_exitos_confirmados"] = max(
        int(fusion.get("total_exitos_confirmados", 0)),
        int(remoto_mem.get("total_exitos_confirmados", 0)),
    )
    fusion["legacy_total_exitos_smoke"] = max(
        int(fusion.get("legacy_total_exitos_smoke", 0)),
        int(remoto_mem.get("legacy_total_exitos_smoke", 0)),
        int(fusion.get("total_exitos", 0)),
    )
    fusion["version"] = 4
    return fusion


def clasificar_error_scraping(mensaje: str) -> str:
    """Clasifica por evidencia de fallo; mencionar SQLite en un diagnóstico no implica bloqueo."""
    txt = str(mensaje or "").lower()
    if re.search(r"\bsolo\s+\d+\s*/\s*\d+\s+v[aá]lidos", txt):
        return "INSUFFICIENT_PRODUCTS"

    reglas = (
        ("SAMPLE_EAN_MISSING", (
            "ean_referencia_ausente_en_html",
            "ean_esperado_en_html=no",
            "ean_reference_not_in_html",
        )),
        ("EXTRACTOR_NO_MATCH", (
            "extractor_no_match",
            "extraer_producto devolvió none",
            "extraer_producto devolvio none",
        )),
        ("SQLITE_LOCK", (
            "database is locked", "database table is locked", "sqlite_busy",
            "sqlite_locked", "operationalerror: database is locked",
        )),
        ("SQLITE", (
            "no se creó el sqlite", "no se creo el sqlite",
            "unable to open database file", "database disk image is malformed",
            "disk i/o error", "sqlite error:", "sqliteexception",
        )),
        ("ZERO_SAVED", ("cero_guardadas", "0 guardadas", "visitadas y 0")),
        ("STAGNATION", ("estancado", "congelado", "sin avance", "sin actividad")),
        ("PRIORITY_QUEUE", ("appendleft", "cola entre fichas", "prioridad de fichas")),
        ("PAGINATION", ("paginación", "paginacion", "soporte de pagin", "sitemap", "no se encontraron páginas")),
        ("EAN_NOT_FOUND", ("ean", "gtin", "código de barras", "codigo de barras")),
        ("MISSING_BRAND", ("marca", "brand")),
        ("BAD_CATEGORY", ("categoría", "categoria", "cat1", "cat2", "shop", "general")),
        ("SYNTAX", ("syntaxerror", "sintaxis", "walrus", ":=")),
        ("TIMEOUT", ("timeout", "timed out", "tiempo de espera")),
    )
    for clave, señales in reglas:
        if any(s in txt for s in señales):
            return clave
    return "OTHER"


def registrar_error_recurrente(
    plataforma: str,
    dominio: str,
    mensaje: str,
    prevencion: str = "",
) -> str:
    """Registra el tipo de fallo para que generaciones y reparaciones futuras lo reciban."""
    clave = clasificar_error_scraping(mensaje)
    plat = (plataforma or "GENERAL").strip() or "GENERAL"
    prevenciones = {
        "PRIORITY_QUEUE": "Usar collections.deque: appendleft() para URLs de muestra/fichas y append() para categorías, paginación y sitemaps; las llamadas deben estar en el crawler real.",
        "PAGINATION": "Implementar next/page/offset/cursor y explorar sitemap XML (<loc>) además de enlaces de categorías; poner topes para evitar bucles y comprobar más de una página.",
        "EAN_NOT_FOUND": "Buscar gtin/ean/barcode/código en JSON-LD, meta, atributos y nodos cercanos; conservar solo EAN GS1 válido y nunca fabricar códigos.",
        "MISSING_BRAND": "Buscar brand/manufacturer en JSON-LD, meta, datos estructurados y especificaciones; devolver None si no hay evidencia, nunca una marca genérica.",
        "BAD_CATEGORY": "Extraer categorías desde breadcrumbs o taxonomía de la ficha, no desde el menú global; normalizar nombres y no usar Home/Shop/General.",
        "SYNTAX": "Compilar el archivo antes de guardarlo y evitar walrus/asignaciones encadenadas; mantener una prueba de sintaxis antes de ejecutar.",
        "SQLITE": "Escribir exclusivamente en la ruta --db, crear esquema de productos, hacer commit y cerrar conexión; no usar DBs globales como fallback.",
        "TIMEOUT": "Reutilizar requests.Session, timeouts explícitos, reintentos con backoff y límites de páginas; no repetir requests sin progreso.",
        "ZERO_SAVED": "Comparar EAN de referencia con HTML y respuesta extraer_producto; si no hay evidencia real, detener pronto y no recorrer miles de URLs inútiles.",
        "STAGNATION": "Comparar URLs visitadas, filas SQLite y timestamps; rescatar solo con evidencia nueva y evitar reiniciar el mismo proceso sin cambio de hipótesis.",
    }
    prevencion_base = prevenciones.get(clave, "Usar la radiografía y los logs de la corrida para formular una hipótesis comprobable.")
    observacion = str(prevencion or "").strip()
    prevencion_final = (prevencion_base + (" Observación: " + observacion if observacion else ""))[:520]
    ahora = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with LOCK_ESTADO:
        data = _leer_o_hidratar_json(MEMORIA_PATRONES_FILE, "memoria_patrones", DEFAULT_MEMORIA)
        item = next(
            (x for x in data.setdefault("errores_recurrentes", [])
             if isinstance(x, dict) and x.get("plataforma") == plat and x.get("error_key") == clave),
            None,
        )
        if item is None:
            item = {
                "plataforma": plat, "error_key": clave, "veces": 0,
                "dominios": [], "detalle": "", "prevencion": "",
            }
            data["errores_recurrentes"].append(item)
        item["veces"] = int(item.get("veces", 0)) + 1
        item["ultima_vez"] = ahora
        item["detalle"] = str(mensaje or "")[:360]
        item["prevencion"] = prevencion_final
        dominios = item.setdefault("dominios", [])
        if dominio and dominio not in dominios:
            dominios.append(dominio)
        item["dominios"] = dominios[-12:]
        data["errores_recurrentes"] = sorted(
            data["errores_recurrentes"], key=lambda x: str(x.get("ultima_vez", "")), reverse=True
        )[:40]
        _escribir_json_atomico(MEMORIA_PATRONES_FILE, data)
    guardar_estado_cloud("memoria_patrones", data)
    return clave

def _fusionar_sensores(local: Dict[str, Any], remoto: Dict[str, Any]) -> Dict[str, Any]:
    combinado = copy.deepcopy(local or {})
    combinado.setdefault("version", 3)
    for clave, valor in (remoto or {}).items():
        actual = combinado.get(clave)
        if clave == "params_basura_globales" and isinstance(valor, list):
            combinado[clave] = list(dict.fromkeys((actual or []) + valor))[-60:]
        elif clave in ("keywords_nodos", "keywords_meta", "keywords_breadcrumbs", "presupuesto_caracteres"):
            destino = combinado.setdefault(clave, {})
            for k, v in (valor or {}).items():
                if isinstance(v, (int, float)) and isinstance(destino.get(k), (int, float)):
                    destino[k] = max(destino[k], v)
                elif k not in destino:
                    destino[k] = copy.deepcopy(v)
        elif clave in ("aprendizaje_fallos", "fuentes_exitosas_por_plataforma"):
            destino = combinado.setdefault(clave, {})
            for plataforma, datos in (valor or {}).items():
                fila = destino.setdefault(plataforma, {})
                for k, v in (datos or {}).items():
                    if isinstance(v, (int, float)) and isinstance(fila.get(k), (int, float)):
                        fila[k] = max(fila[k], v)
                    elif k == "ultima_vez":
                        fila[k] = max(str(fila.get(k, "")), str(v))
                    elif k not in fila or not fila[k]:
                        fila[k] = copy.deepcopy(v)
        elif isinstance(valor, dict) and isinstance(actual, dict):
            destino = combinado.setdefault(clave, {})
            for k, v in valor.items():
                if isinstance(v, (int, float)) and isinstance(destino.get(k), (int, float)):
                    destino[k] = max(destino[k], v)
                elif k not in destino:
                    destino[k] = copy.deepcopy(v)
        elif clave not in combinado:
            combinado[clave] = copy.deepcopy(valor)
    combinado["version"] = max(int(combinado.get("version", 1)), int((remoto or {}).get("version", 1)))
    return combinado


def _reportar_error_sync(tipo: str, exc: Exception) -> None:
    ahora = time.monotonic()
    ultimo = _ULTIMO_ERROR_SYNC_LOG.get(tipo, 0.0)
    if ahora - ultimo >= 300:
        _ULTIMO_ERROR_SYNC_LOG[tipo] = ahora
        print(f"[MEMORIA][SYNC][{tipo}] {type(exc).__name__}: {str(exc)[:220]}", flush=True)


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
    except Exception as exc:
        _reportar_error_sync("memoria_patrones", exc)

    try:
        remoto_sens = cargar_estado_cloud("sensores_radiografia")
        if isinstance(remoto_sens, dict) and remoto_sens:
            local_sens = _leer_o_hidratar_json(SENSORES_RADIOGRAFIA_FILE, "sensores_radiografia", {})
            combinado = _fusionar_sensores(local_sens, remoto_sens)
            if combinado != local_sens:
                _escribir_json_atomico(SENSORES_RADIOGRAFIA_FILE, combinado)
    except Exception as exc:
        _reportar_error_sync("sensores_radiografia", exc)


def cargar_progreso() -> Dict[str, Any]:
    sincronizar_aprendizaje_desde_cloud(forzar=False)
    default_prog = {
        "scrapers_validados": [],
        "completados": [],
        "saltados": [],
        "descartados_triaje": [],
        "cola_ejecucion": [],
        "cola_internacional": [],
        "cola_revision_mercado": [],
        "mercados_tiendas": {},
        "scrapers_cuarentena": {},
        "scrapers_reparaciones": {},
        "scrapers_metadata": {},
        "entradas_tienda_invalidas": [],
    }
    migrado = False
    with LOCK_ESTADO:
        progreso = _leer_o_hidratar_json(PROGRESO_FILE, "progreso_scrapers", default_prog)
        if not isinstance(progreso, dict):
            progreso = dict(default_prog)
        validados = progreso.setdefault("scrapers_validados", [])
        legacy = progreso.get("completados", [])
        if isinstance(legacy, list) and legacy:
            vistos = {str(d).strip().lower() for d in validados}
            for dominio in legacy:
                limpio = str(dominio or "").strip()
                if limpio and limpio.lower() not in vistos:
                    validados.append(limpio)
                    vistos.add(limpio.lower())
            # El campo antiguo contaba scrapers generados/validados, no crawls terminados.
            progreso["completados"] = []
            migrado = True
        progreso.setdefault("saltados", [])
        progreso.setdefault("descartados_triaje", [])
        progreso.setdefault("cola_ejecucion", [])
        progreso.setdefault("cola_internacional", [])
        progreso.setdefault("cola_revision_mercado", [])
        progreso.setdefault("mercados_tiendas", {})
        progreso.setdefault("scrapers_cuarentena", {})
        progreso.setdefault("scrapers_reparaciones", {})
        historial = progreso.setdefault("entradas_tienda_invalidas", [])
        if not isinstance(historial, list):
            historial = []
            progreso["entradas_tienda_invalidas"] = historial

        # Todo estado que represente un dominio debe contener un host real.
        # Las rutas/archivos históricos se archivan y dejan de ser ejecutables.
        from core.mercados import normalizar_host_tienda

        def archivar_invalida(origen: str, valor: Any) -> None:
            limpio = str(valor or "").split("?", 1)[0].strip()[:160]
            if not limpio:
                return
            previo = next(
                (
                    item for item in reversed(historial)
                    if isinstance(item, dict)
                    and item.get("origen") == origen
                    and item.get("valor") == limpio
                ),
                None,
            )
            ahora = datetime.now(timezone.utc).isoformat()
            if previo is not None:
                previo["veces"] = int(previo.get("veces", 1)) + 1
                previo["ultima_vez"] = ahora
            else:
                historial.append({
                    "origen": origen,
                    "valor": limpio,
                    "motivo": "ENTRADA_NO_ES_HOST_VALIDO",
                    "veces": 1,
                    "detectado_en": ahora,
                    "ultima_vez": ahora,
                })

        listas_dominio = (
            "scrapers_validados",
            "completados",
            "saltados",
            "descartados_triaje",
            "cola_ejecucion",
            "cola_internacional",
            "cola_revision_mercado",
        )
        for clave in listas_dominio:
            lista = progreso.get(clave)
            if not isinstance(lista, list):
                continue
            limpia = []
            vistos = set()
            for valor in lista:
                host = normalizar_host_tienda(valor)
                if not host:
                    archivar_invalida(clave, valor)
                    migrado = True
                    continue
                if host not in vistos:
                    limpia.append(host)
                    vistos.add(host)
            if limpia != lista:
                progreso[clave] = limpia
                migrado = True

        mapas_dominio = (
            "mercados_tiendas",
            "scrapers_cuarentena",
            "scrapers_reparaciones",
            "scrapers_metadata",
        )
        for clave in mapas_dominio:
            mapa_dominios = progreso.get(clave)
            if not isinstance(mapa_dominios, dict):
                continue
            limpio = {}
            for valor, registro in mapa_dominios.items():
                host = normalizar_host_tienda(valor)
                if not host:
                    archivar_invalida(clave, valor)
                    migrado = True
                    continue
                if host not in limpio or not isinstance(limpio[host], dict):
                    limpio[host] = registro
            if limpio != mapa_dominios:
                progreso[clave] = limpio
                migrado = True

        if len(historial) > 200:
            progreso["entradas_tienda_invalidas"] = historial[-200:]
            migrado = True

        progreso["sanitizacion_hosts_version"] = 1
        if migrado:
            _escribir_json_atomico(PROGRESO_FILE, progreso)
    if migrado:
        guardar_estado_cloud("progreso_scrapers", progreso)
        print(
            f"[TRIAJE HOSTS] Estado de tiendas saneado; "
            f"muestras archivadas={len(progreso.get('entradas_tienda_invalidas') or [])}.",
            flush=True,
        )
    return progreso


def guardar_progreso(progreso: Dict[str, Any], sync_nube: bool = True) -> None:
    with LOCK_ESTADO:
        _escribir_json_atomico(PROGRESO_FILE, progreso)
    if sync_nube:
        guardar_estado_cloud("progreso_scrapers", progreso)


def obtener_estado_reparacion_scraper(dominio: str) -> Dict[str, Any]:
    host = str(dominio or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return {}
    progreso = cargar_progreso()
    estados = progreso.get("scrapers_reparaciones") or {}
    registro = estados.get(host, {}) if isinstance(estados, dict) else {}
    return dict(registro) if isinstance(registro, dict) else {}


def registrar_resultado_reparacion_scraper(
    dominio: str,
    resultado: str,
    attempt_id: str = "",
    detalle: str = "",
) -> Dict[str, Any]:
    """Persiste si un parche funcionó en ejecución real o falló dos veces."""
    host = str(dominio or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        raise ValueError("No se puede registrar una reparación sin dominio.")

    progreso = cargar_progreso()
    estados = progreso.setdefault("scrapers_reparaciones", {})
    registro = estados.setdefault(host, {
        "parches_aplicados": 0,
        "fallos_consecutivos": 0,
        "pendiente_verificacion": False,
    })
    resultado = str(resultado or "").upper()
    ahora = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    if resultado == "PARCHE_APLICADO":
        registro["parches_aplicados"] = int(registro.get("parches_aplicados", 0)) + 1
        registro["pendiente_verificacion"] = True
        registro["attempt_id_parche"] = str(attempt_id or "")
        registro["parche_aplicado_en"] = ahora
        registro["ultimo_detalle"] = str(detalle or "")[:500]
    elif resultado == "MEJORO":
        registro["fallos_consecutivos"] = 0
        registro["pendiente_verificacion"] = False
        registro["ultimo_resultado"] = "MEJORO"
        registro["ultimo_attempt_evaluado"] = str(attempt_id or "")
        registro["ultima_mejora_en"] = ahora
        registro["ultimo_detalle"] = str(detalle or "")[:500]
    elif resultado in {"SIN_PARCHE", "SIN_MEJORA"}:
        intento = str(attempt_id or "")
        if intento and registro.get("ultimo_attempt_fallido") == intento:
            return dict(registro)
        registro["fallos_consecutivos"] = int(registro.get("fallos_consecutivos", 0)) + 1
        registro["pendiente_verificacion"] = False
        registro["ultimo_resultado"] = resultado
        registro["ultimo_attempt_fallido"] = intento
        registro["ultima_falla_en"] = ahora
        registro["ultimo_detalle"] = str(detalle or "")[:500]
    else:
        raise ValueError(f"Resultado de reparación desconocido: {resultado}")

    cuarentena_recomendada = int(registro.get("fallos_consecutivos", 0)) >= 2
    registro["cuarentena_recomendada"] = cuarentena_recomendada
    progreso["scrapers_reparaciones"] = estados
    guardar_progreso(progreso, sync_nube=True)
    print(
        f"[REPARACIÓN SCRAPER] {host} | resultado={resultado} | "
        f"fallos_consecutivos={registro.get('fallos_consecutivos', 0)} | "
        f"cuarentena_recomendada={cuarentena_recomendada}",
        flush=True,
    )
    return dict(registro)


def marcar_scraper_en_cuarentena(
    dominio: str,
    motivo: str,
    detalles: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Bloquea persistentemente un scraper que agotó reparaciones sin extraer productos."""
    host = str(dominio or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        raise ValueError("No se puede poner en cuarentena un dominio vacío.")

    progreso = cargar_progreso()
    cuarentena = progreso.setdefault("scrapers_cuarentena", {})
    anterior = cuarentena.get(host, {}) if isinstance(cuarentena, dict) else {}
    registro = {
        "motivo": str(motivo or "Extracción sin resultados tras reparaciones")[:700],
        "intentos_cuarentena": int(anterior.get("intentos_cuarentena", 0)) + 1,
        "actualizado_en": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "engine_fingerprint": calcular_fingerprint_motor_scrapers(),
        "detalles": dict(detalles or {}),
    }
    cuarentena[host] = registro
    progreso["scrapers_cuarentena"] = cuarentena
    progreso["cola_ejecucion"] = [
        d for d in progreso.get("cola_ejecucion", [])
        if str(d or "").strip().lower().removeprefix("www.") != host
    ]
    guardar_progreso(progreso, sync_nube=True)
    print(
        f"[CUARENTENA SCRAPER] {host}: {registro['motivo']} | "
        "no se volverá a ejecutar automáticamente hasta revisión.",
        flush=True,
    )
    return registro


def promover_aprendizajes_intentos_completos(limite: int = 50) -> Dict[str, int]:
    """
    Promueve únicamente candidatos ligados a intentos COMPLETE y medidos.

    El smoke test nunca incrementa contadores ni patrones confirmados. La
    promoción es idempotente por attempt_id y candidate_id: si falla el update
    final del ledger, el siguiente ciclo reconoce el patrón ya persistido y
    termina de marcar el intento sin duplicar el aprendizaje.
    """
    resultado = {
        "consultados": 0,
        "promovidos": 0,
        "sin_ganancia": 0,
        "no_atribuibles": 0,
        "errores": 0,
    }
    try:
        from core.supabase_sync import obtener_cliente_supabase

        cliente = obtener_cliente_supabase()
        if cliente is None:
            resultado["errores"] += 1
            print("[APRENDIZAJE] Supabase no disponible; se pospone la promoción.", flush=True)
            return resultado

        respuesta = (
            cliente.table("scraper_attempts")
            .select("*")
            .eq("sync_status", "COMPLETE")
            .eq("learning_status", "PENDING")
            .order("sync_completed_at")
            .limit(max(1, min(int(limite), 200)))
            .execute()
        )
        intentos = respuesta.data or []
        resultado["consultados"] = len(intentos)

        def marcar(attempt_id: str, estado: str, detalle: str = "") -> bool:
            payload = {"learning_status": estado}
            if detalle:
                payload["learning_error_text"] = detalle[:1000]
            try:
                cliente.table("scraper_attempts").update(payload).eq(
                    "attempt_id", attempt_id
                ).eq("learning_status", "PENDING").execute()
                return True
            except Exception as exc:
                resultado["errores"] += 1
                print(
                    f"[APRENDIZAJE] No se pudo marcar {attempt_id} como {estado}: "
                    f"{type(exc).__name__}: {str(exc)[:160]}",
                    flush=True,
                )
                return False

        for intento in intentos:
            attempt_id = str(intento.get("attempt_id") or "").strip()
            candidato = intento.get("learning_candidate")
            if not isinstance(candidato, dict):
                candidato = {}
            candidate_id = str(
                intento.get("learning_candidate_id") or candidato.get("candidate_id") or ""
            ).strip()
            dominio = str(intento.get("domain_name") or candidato.get("domain") or "").strip()
            plataforma = str(intento.get("platform") or candidato.get("platform") or "Desconocida").strip()
            estrategia = str(intento.get("strategy") or candidato.get("strategy") or "").strip()
            sha_ledger = str(intento.get("scraper_sha256") or "")
            sha_candidato = str(candidato.get("scraper_sha256") or "")
            calidad = str(intento.get("quality_measurement") or "UNKNOWN")
            nuevo = intento.get("new_unique_ean_confirmed")
            actualizado = intento.get("products_updated_confirmed")
            rechazado = intento.get("products_quality_rejected")
            evaluados = intento.get("rows_evaluated")
            urls = intento.get("urls_delta")
            duracion = intento.get("duration_seconds")

            if (
                not attempt_id or not candidate_id or not dominio
                or not isinstance(candidato, dict) or not candidato
                or str(candidato.get("learning_status") or "") != "PENDING"
                or not sha_ledger or sha_ledger != sha_candidato
                or calidad not in {"KNOWN_POSITIVE", "KNOWN_ZERO"}
                or not isinstance(nuevo, int) or isinstance(nuevo, bool) or nuevo < 0
                or not isinstance(actualizado, int) or isinstance(actualizado, bool) or actualizado < 0
                or not isinstance(rechazado, int) or isinstance(rechazado, bool) or rechazado < 0
                or not isinstance(evaluados, int) or isinstance(evaluados, bool) or evaluados < 0
                or not isinstance(urls, int) or isinstance(urls, bool) or urls < 0
                or not isinstance(duracion, (int, float)) or isinstance(duracion, bool)
                or not __import__("math").isfinite(float(duracion)) or float(duracion) <= 0
            ):
                if attempt_id and marcar(
                    attempt_id, "UNATTRIBUTED",
                    "Candidato ausente/inconsistente, SHA distinto o métricas de calidad incompletas.",
                ):
                    resultado["no_atribuibles"] += 1
                continue

            utiles = int(nuevo) + int(actualizado)
            if utiles <= 0:
                if marcar(
                    attempt_id, "NO_GAIN",
                    "Sync COMPLETE, pero no hubo EAN nuevos confirmados ni productos actualizados.",
                ):
                    progreso = cargar_progreso()
                    meta = progreso.setdefault("scrapers_metadata", {}).get(dominio)
                    if isinstance(meta, dict) and meta.get("candidate_id") == candidate_id:
                        meta["learning_status"] = "NO_GAIN"
                        meta["last_attempt_id"] = attempt_id
                        guardar_progreso(progreso, sync_nube=True)
                    resultado["sin_ganancia"] += 1
                continue

            try:
                segundos = float(duracion)
                urls_n = int(urls)
                tasa_hora = round(utiles * 3600.0 / segundos, 4)
                yield_100_urls = round(utiles * 100.0 / max(1, urls_n), 4)
                tasa_rechazo = round(int(rechazado) / max(1, int(evaluados)), 6)
                score = round(tasa_hora + yield_100_urls - (100.0 * tasa_rechazo), 4)
            except (TypeError, ValueError, OverflowError):
                if marcar(attempt_id, "UNATTRIBUTED", "No se pudieron calcular métricas de rendimiento reproducibles."):
                    resultado["no_atribuibles"] += 1
                continue

            promovido_existente = False
            with LOCK_ESTADO:
                memoria_local = _leer_o_hidratar_json(
                    MEMORIA_PATRONES_FILE, "memoria_patrones", DEFAULT_MEMORIA
                )
                memoria_remota = cargar_estado_cloud("memoria_patrones")
                memoria = _fusionar_memorias(
                    memoria_local,
                    memoria_remota if isinstance(memoria_remota, dict) else {},
                )
                memoria["legacy_total_exitos_smoke"] = max(
                    int(memoria.get("legacy_total_exitos_smoke", 0)),
                    int(memoria.get("total_exitos", 0)),
                )
                plataformas = memoria.setdefault("plataformas", {})
                bucket = plataformas.setdefault(
                    plataforma,
                    {"exitos": 0, "exitos_confirmados": 0, "patrones": []},
                )
                bucket.setdefault("exitos_confirmados", 0)
                bucket.setdefault("patrones", [])

                patrones_globales = memoria.setdefault("patrones_globales", [])
                patrones_actuales = list(bucket.get("patrones") or [])
                legacy = list(bucket.get("patrones_legacy_no_verificados") or [])
                confirmados = []
                for patron_prev in patrones_actuales:
                    if (
                        isinstance(patron_prev, dict)
                        and patron_prev.get("sync_status") == "COMPLETE"
                        and patron_prev.get("learning_status") == "PROMOTED"
                    ):
                        confirmados.append(patron_prev)
                    elif patron_prev not in legacy:
                        legacy.append(patron_prev)
                bucket["patrones_legacy_no_verificados"] = legacy[-100:]

                if any(
                    isinstance(p, dict)
                    and (
                        str(p.get("attempt_id") or "") == attempt_id
                        or str(p.get("candidate_id") or "") == candidate_id
                    )
                    for p in confirmados + patrones_globales
                ):
                    promovido_existente = True
                else:
                    patron = {
                        "attempt_id": attempt_id,
                        "candidate_id": candidate_id,
                        "dominio_origen": dominio,
                        "fecha": str(intento.get("sync_completed_at") or datetime.now(timezone.utc).isoformat())[:10],
                        "score": score,
                        "estrategia": estrategia[:160],
                        "fuentes_datos": list(candidato.get("sources") or ["HTML_BS4"]),
                        "selectores_css": list(candidato.get("css_selectors") or [])[:10],
                        "snippet_extractor": str(candidato.get("extractor_snippet") or "")[:1000],
                        "scraper_sha256": sha_ledger,
                        "generator_prompt_version": candidato.get("generator_prompt_version"),
                        "memory_hash": candidato.get("memory_hash"),
                        "memory_version": candidato.get("memory_version"),
                        "sync_status": "COMPLETE",
                        "learning_status": "PROMOTED",
                        "quality_measurement": calidad,
                        "metricas_produccion": {
                            "nuevos_ean_confirmados": int(nuevo),
                            "productos_actualizados_confirmados": int(actualizado),
                            "productos_utiles_confirmados": utiles,
                            "urls_recorridas": urls_n,
                            "duracion_segundos": segundos,
                            "productos_rechazados_calidad": int(rechazado),
                            "filas_evaluadas": int(evaluados),
                            "utiles_por_hora": tasa_hora,
                            "utiles_por_100_urls": yield_100_urls,
                            "tasa_rechazo": tasa_rechazo,
                        },
                    }
                    confirmados.append(patron)
                    confirmados.sort(
                        key=lambda p: (
                            float(p.get("score", 0) or 0),
                            str(p.get("fecha", "")),
                            str(p.get("attempt_id") or ""),
                        ),
                        reverse=True,
                    )
                    bucket["patrones"] = confirmados[:8]
                    bucket["exitos_confirmados"] = int(bucket.get("exitos_confirmados", 0)) + 1
                    memoria["total_exitos_confirmados"] = int(
                        memoria.get("total_exitos_confirmados", 0)
                    ) + 1
                    memoria["version"] = 4
                    _escribir_json_atomico(MEMORIA_PATRONES_FILE, memoria)

            if not promovido_existente:
                try:
                    guardado_cloud = guardar_estado_cloud("memoria_patrones", memoria)
                    if not guardado_cloud:
                        raise RuntimeError("guardar_estado_cloud no confirmó la escritura")
                except Exception as exc:
                    resultado["errores"] += 1
                    print(
                        f"[APRENDIZAJE] No se marca {attempt_id}: la memoria todavía no quedó "
                        f"persistida en Supabase ({type(exc).__name__}: {str(exc)[:160]}).",
                        flush=True,
                    )
                    # Leave the ledger row PENDING so another cycle can retry safely.
                    continue

            progreso = cargar_progreso()
            metadatos = progreso.setdefault("scrapers_metadata", {})
            meta = metadatos.get(dominio)
            if isinstance(meta, dict) and meta.get("candidate_id") == candidate_id:
                meta["learning_status"] = "PROMOTED"
                meta["promoted_attempt_id"] = attempt_id
                meta["score_produccion"] = score
                guardar_progreso(progreso, sync_nube=True)

            if marcar(attempt_id, "PROMOTED"):
                resultado["promovidos"] += 1
                if not promovido_existente:
                    try:
                        from generador.radiografia import (
                            cargar_sensores_evolutivos,
                            guardar_sensores_evolutivos,
                            registrar_exito_sensor,
                        )

                        sensores = cargar_sensores_evolutivos()
                        sensores["corridas_analizadas"] = int(
                            sensores.get("corridas_analizadas", 0)
                        ) + 1
                        guardar_sensores_evolutivos(sensores, sync_nube=True)
                        registrar_exito_sensor(
                            plataforma,
                            list(candidato.get("sources") or ["HTML_BS4"]),
                        )
                    except Exception as sensor_exc:
                        print(
                            f"[APRENDIZAJE] Patrón promovido {attempt_id}, pero sensores "
                            f"no actualizados: {type(sensor_exc).__name__}: {str(sensor_exc)[:140]}",
                            flush=True,
                        )

    except Exception as exc:
        resultado["errores"] += 1
        print(
            f"[APRENDIZAJE] Promotor de resultados COMPLETE falló: "
            f"{type(exc).__name__}: {str(exc)[:220]}",
            flush=True,
        )
    return resultado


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
