from __future__ import annotations

import copy
import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse

from config import REPORTE_FILE, VTEX_ARCHIVE_FILE
from core.generation_backoff import dominios_bloqueados_generacion as obtener_dominios_bloqueados_generacion
from core.memoria_evolutiva import (
    calcular_fingerprint_motor_scrapers,
    cargar_progreso,
    guardar_progreso,
    motivo_revalidacion_cuarentena,
    registrar_revalidacion_scraper_cuarentena,
)
from core.procesos import quitar_www
from core.supabase_sync import cargar_estado_cloud, guardar_estado_cloud
from core.mercados import (
    cargar_mapa_mercados,
    clasificar_dominio,
    registrar_clasificacion_verificada,
    guardar_mapa_mercados,
    normalizar_host_tienda,
)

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


def normalizar_tiendas_entrada(
    data: Dict[str, Any],
    mapa_mercados: Dict[str, Any] | None = None,
) -> List[Dict[str, Any]]:
    """
    Consolida tiendas conservando mercado, evidencias y URLs históricas.
    La función no borra ni descarta tiendas internacionales/desconocidas.
    """
    agrupadas: Dict[str, Dict[str, Any]] = {}
    vtex_tiendas: List[Dict[str, Any]] = []
    vtex_registros: List[Dict[str, Any]] = []
    rechazos_entrada: List[Dict[str, str]] = []
    mapa = mapa_mercados or cargar_mapa_mercados(remoto=True)

    def registrar_rechazo(valor: Any, origen: str, motivo: str) -> None:
        limpio = str(valor or "").split("?", 1)[0].strip()[:160]
        rechazos_entrada.append({
            "valor": limpio,
            "origen": origen,
            "motivo": motivo,
        })

    def es_vtex(item: Dict[str, Any]) -> bool:
        return str(item.get("plataforma", "")).strip().upper() == "VTEX"

    def clasificar(dom: str, fuente: Dict[str, Any]) -> Dict[str, Any]:
        estado = str(fuente.get("estado_mercado") or "").upper()
        fuente_clasif = str(fuente.get("fuente_mercado") or "")
        hint = ""
        if estado in {"AR_ACTIVO", "INTERNACIONAL"} and fuente_clasif in {
            "evidencia_html", "tld", "manual", "registro_verificado"
        }:
            hint = str(fuente.get("mercado") or "")
        return clasificar_dominio(dom, mapa, mercado_hint=hint)

    def obtener_bucket(dom: str, fuente: Dict[str, Any]) -> Dict[str, Any]:
        dom = quitar_www(dom)
        clasif = clasificar(dom, fuente)
        bucket = agrupadas.setdefault(dom, {
            "dominio": dom,
            "plataforma": fuente.get("plataforma", "Desconocida"),
            "urls_muestra": [],
            "mercado": clasif["mercado"],
            "estado_mercado": clasif["estado"],
            "confianza_mercado": clasif["confianza"],
            "fuente_mercado": clasif["fuente"],
            "evidencias_mercado": list(clasif["evidencias"]),
        })
        if clasif["mercado"] != "UNKNOWN" and (
            bucket.get("mercado") == "UNKNOWN"
            or float(clasif["confianza"]) >= float(bucket.get("confianza_mercado", 0.0))
        ):
            bucket.update({
                "mercado": clasif["mercado"],
                "estado_mercado": clasif["estado"],
                "confianza_mercado": clasif["confianza"],
                "fuente_mercado": clasif["fuente"],
                "evidencias_mercado": list(clasif["evidencias"]),
            })
        if fuente.get("plataforma"):
            bucket["plataforma"] = fuente["plataforma"]
        return bucket

    for tienda in data.get("tiendas_agrupadas", []):
        if not isinstance(tienda, dict):
            continue
        if es_vtex(tienda):
            vtex_tiendas.append(copy.deepcopy(tienda))
            continue
        dominio_original = str(tienda.get("dominio") or "").strip()
        dominio = normalizar_host_tienda(dominio_original)
        if not dominio:
            registrar_rechazo(dominio_original, "tiendas_agrupadas", "DOMINIO_NO_HOST_VALIDO")
            continue
        bucket = obtener_bucket(dominio, tienda)
        urls_existentes = {m.get("url") for m in bucket["urls_muestra"]}
        for muestra in tienda.get("urls_muestra", []):
            if isinstance(muestra, dict) and muestra.get("url") and muestra["url"] not in urls_existentes:
                bucket["urls_muestra"].append(copy.deepcopy(muestra))
                urls_existentes.add(muestra["url"])

    # Acepta tanto formatos históricos como el formato acumulativo actual del extractor.
    for clave in ("urls", "resultados", "items", "todas_las_urls_verificadas"):
        if not isinstance(data.get(clave), list):
            continue
        for item in data[clave]:
            if not isinstance(item, dict):
                continue
            if es_vtex(item):
                vtex_registros.append({"origen": clave, "registro": copy.deepcopy(item)})
                continue
            url = str(item.get("url") or "").strip()
            ean = str(item.get("ean") or item.get("ean_buscado") or "").strip()
            if not url or not ean:
                continue
            partes_url = urlparse(url)
            if (
                partes_url.scheme.lower() not in {"http", "https"}
                or not partes_url.netloc
                or partes_url.username
                or partes_url.password
            ):
                registrar_rechazo(url, clave, "URL_PRODUCTO_NO_ABSOLUTA_HTTP")
                continue
            dominio = normalizar_host_tienda(partes_url.netloc)
            if not dominio:
                registrar_rechazo(url, clave, "HOST_URL_PRODUCTO_INVALIDO")
                continue
            bucket = obtener_bucket(dominio, item)
            if url not in {m.get("url") for m in bucket["urls_muestra"]}:
                bucket["urls_muestra"].append({
                    "url": url,
                    "ean": ean,
                    "producto": item.get("producto", item.get("nombre", item.get("producto_referencia", ""))),
                    "rubro": item.get("rubro", ""),
                    "ubicacion_ean": item.get("ubicacion_ean", []),
                    "mercado": item.get("mercado", bucket.get("mercado", "UNKNOWN")),
                })

    if rechazos_entrada:
        progreso = cargar_progreso()
        historial = progreso.setdefault("entradas_tienda_invalidas", [])
        for rechazo in rechazos_entrada:
            previo = next(
                (
                    item for item in reversed(historial)
                    if isinstance(item, dict)
                    and item.get("origen") == rechazo["origen"]
                    and item.get("valor") == rechazo["valor"]
                    and item.get("motivo") == rechazo["motivo"]
                ),
                None,
            )
            ahora = datetime.now(timezone.utc).isoformat()
            if previo is not None:
                previo["veces"] = int(previo.get("veces", 1)) + 1
                previo["ultima_vez"] = ahora
            else:
                historial.append({
                    **rechazo,
                    "veces": 1,
                    "detectado_en": ahora,
                    "ultima_vez": ahora,
                })
        progreso["entradas_tienda_invalidas"] = historial[-200:]
        guardar_progreso(progreso, sync_nube=True)
        print(
            f"[TRIAJE HOSTS] Rechazadas {len(rechazos_entrada)} entradas sin host válido; "
            f"historial={len(progreso['entradas_tienda_invalidas'])}.",
            flush=True,
        )

    mapa_actualizado = mapa
    for tienda in agrupadas.values():
        mapa_actualizado = registrar_clasificacion_verificada(mapa_actualizado, {
            "dominio": tienda["dominio"],
            "mercado": tienda.get("mercado"),
            "confianza": tienda.get("confianza_mercado", 0.0),
            "fuente": tienda.get("fuente_mercado", "registro_verificado"),
            "evidencias": tienda.get("evidencias_mercado", []),
        })
    if mapa_actualizado != mapa:
        guardar_mapa_mercados(mapa_actualizado, sincronizar_cloud=True)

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
    guardar_estado_cloud("urls_vtex_analisis", archivo_vtex)
    if vtex_tiendas or vtex_registros:
        print(
            f"[VTEX ARCHIVO] Conservadas {len(vtex_tiendas)} tiendas y {len(vtex_registros)} registros "
            f"en {VTEX_ARCHIVE_FILE}; excluidos del scraping.",
            flush=True,
        )

    return list(agrupadas.values())



def calcular_score_conveniencia(tienda: Dict[str, Any], memoria: Dict[str, Any]) -> Tuple[int, str]:
    dom = tienda["dominio"].lower()
    plat = str(tienda.get("plataforma") or "Desconocida").strip()
    muestras = tienda.get("urls_muestra") or []
    score = 0
    razones: List[str] = []

    estado = str(tienda.get("estado_mercado") or "").upper()
    fuente_clasif = str(tienda.get("fuente_mercado") or "")
    hint = str(tienda.get("mercado") or "") if (
        estado in {"AR_ACTIVO", "INTERNACIONAL"}
        and fuente_clasif in {"evidencia_html", "tld", "manual", "registro_verificado"}
    ) else ""
    clasif = clasificar_dominio(dom, cargar_mapa_mercados(remoto=True), mercado_hint=hint)
    if any(bad in dom for bad in DOMINIOS_BLOQUEADOS_TRIAJE):
        return -100, "dominio bloqueado"
    if clasif["mercado"] != "AR":
        return -100, f"mercado {clasif['mercado']} ({clasif['estado']})"

    es_ar = True
    score += 20
    razones.append(f"mercado AR ({clasif['fuente']})")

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
    cambio_prog = False
    dominios_revalidados: set[str] = set()
    fingerprint_motor_actual = calcular_fingerprint_motor_scrapers()

    # Reabrir cuarentenas solo cuando cambió el motor compartido o expiró la
    # cuarentena legacy. La decisión deja historial y no salta estados
    # terminales como completados o descartados del triaje.
    cuarentenas = progreso.get("scrapers_cuarentena") or {}
    if isinstance(cuarentenas, dict) and cuarentenas:
        fingerprint_actual = fingerprint_motor_actual
        for dominio_cuarentena, registro in list(cuarentenas.items()):
            motivo_revalidacion = motivo_revalidacion_cuarentena(
                registro,
                fingerprint_actual,
            )
            if not motivo_revalidacion:
                continue
            historico = registrar_revalidacion_scraper_cuarentena(
                progreso,
                dominio_cuarentena,
                fingerprint_actual,
                motivo_revalidacion,
            )
            if historico is None:
                continue

            dominio_normalizado = quitar_www(
                str(dominio_cuarentena or "")
            ).strip().lower()
            if not dominio_normalizado:
                continue
            dominios_revalidados.add(dominio_normalizado)

            # Quitar marcas históricas que bloquearían la regeneración. La
            # cuarentena original permanece íntegra en scrapers_cuarentena_historial.
            for clave_lista in ("scrapers_validados", "saltados"):
                valores = progreso.get(clave_lista)
                if isinstance(valores, list):
                    filtrados = [
                        valor
                        for valor in valores
                        if quitar_www(str(valor or "")).strip().lower()
                        != dominio_normalizado
                    ]
                    if filtrados != valores:
                        progreso[clave_lista] = filtrados
            cambio_prog = True
            print(
                f"[CUARENTENA REVALIDADA] {dominio_normalizado}: "
                f"{motivo_revalidacion}; vuelve a ser elegible para triaje.",
                flush=True,
            )

    # Recuperar dominios cuya cuarentena ya se movió al historial por una
    # ruta anterior que no limpió las marcas legacy. Solo se reconcilian
    # eventos cuyo último resultado de reparación sigue siendo REVALIDACION_MOTOR
    # y cuya marca de skip continúa presente; un fallo posterior, una cuarentena
    # activa o un estado terminal mantienen el bloqueo.
    historial = progreso.get("scrapers_cuarentena_historial") or []
    reparaciones = progreso.get("scrapers_reparaciones") or {}
    saltados_actuales = progreso.get("saltados") or []
    completados_actuales = progreso.get("completados") or []
    descartados_actuales = progreso.get("descartados_triaje") or []
    cuarentenas_actuales = progreso.get("scrapers_cuarentena") or {}

    def normalizar_host(valor: Any) -> str:
        return quitar_www(str(valor or "")).strip().lower()

    dominios_bloqueados_reintento, cambio_bloqueos = obtener_dominios_bloqueados_generacion(
        progreso,
        fingerprint_motor_actual,
    )
    if cambio_bloqueos:
        cambio_prog = True

    saltados_normalizados = {
        normalizar_host(valor) for valor in saltados_actuales if normalizar_host(valor)
    }
    terminales = {
        normalizar_host(valor)
        for lista in (completados_actuales, descartados_actuales)
        for valor in lista
        if normalizar_host(valor)
    }
    cuarentenas_activas = {
        normalizar_host(valor)
        for valor in cuarentenas_actuales
        if normalizar_host(valor)
    }

    ultimo_evento_revalidacion: Dict[str, Dict[str, Any]] = {}
    if isinstance(historial, list):
        for evento in reversed(historial):
            if not isinstance(evento, dict):
                continue
            host = normalizar_host(evento.get("dominio"))
            if not host or host in ultimo_evento_revalidacion:
                continue
            ultimo_evento_revalidacion[host] = evento

    if isinstance(reparaciones, dict):
        for host in sorted(saltados_normalizados):
            if host in terminales or host in cuarentenas_activas:
                continue
            evento = ultimo_evento_revalidacion.get(host)
            reparacion = reparaciones.get(host)
            if not isinstance(evento, dict) or not isinstance(reparacion, dict):
                continue
            if evento.get("motivo_revalidacion") not in {
                "MOTOR_COMPARTIDO_ACTUALIZADO",
                "CUARENTENA_LEGACY_REVALIDADA_POR_ANTIGUEDAD",
            }:
                continue
            if reparacion.get("ultimo_resultado") != "REVALIDACION_MOTOR":
                continue
            fecha_evento = str(evento.get("revalidado_en") or "")
            fecha_reparacion = str(reparacion.get("revalidacion_motor_en") or "")
            fingerprint_evento = str(evento.get("fingerprint_actual") or "")
            fingerprint_reparacion = str(
                reparacion.get("revalidacion_motor_fingerprint") or ""
            )
            if not fecha_evento or fecha_evento != fecha_reparacion:
                continue
            if not fingerprint_evento or fingerprint_evento != fingerprint_reparacion:
                continue

            # La marca legacy se limpia una sola vez por evento de revalidación.
            # Si el scraper vuelve a fallar y se agrega otra vez a "saltados", no
            # debe desbloquearse en cada vuelta del triaje con el mismo evento.
            consumida_en = str(
                reparacion.get("revalidacion_historica_consumida_en") or ""
            )
            fingerprint_consumido = str(
                reparacion.get("revalidacion_historica_consumida_fingerprint") or ""
            )
            if (
                consumida_en == fecha_evento
                and fingerprint_consumido == fingerprint_evento
            ):
                continue

            reparacion["revalidacion_historica_consumida_en"] = fecha_evento
            reparacion["revalidacion_historica_consumida_fingerprint"] = fingerprint_evento

            for clave_lista in ("scrapers_validados", "saltados"):
                valores = progreso.get(clave_lista)
                if isinstance(valores, list):
                    filtrados = [
                        valor for valor in valores
                        if normalizar_host(valor) != host
                    ]
                    if filtrados != valores:
                        progreso[clave_lista] = filtrados
            dominios_revalidados.add(host)
            cambio_prog = True
            print(
                f"[CUARENTENA HISTÓRICA RECONCILIADA] {host}: "
                "se eliminó una marca legacy residual tras REVALIDACION_MOTOR.",
                flush=True,
            )

    # Un scraper validado cuyo contrato actual exige migración no puede
    # ejecutarse todavía. Debe volver al generador para reemplazar el artefacto
    # legacy; si permanece en scrapers_validados, triaje lo excluye para siempre
    # mientras el encolador lo bloquea (deadlock de regeneración).
    migraciones = progreso.get("scrapers_migracion_contrato") or {}
    if not isinstance(migraciones, dict):
        migraciones = {}

    dominios_pendientes_migracion = {
        quitar_www(str(dominio or "")).strip().lower()
        for dominio, registro in migraciones.items()
        if isinstance(registro, dict)
        and str(registro.get("status") or "").upper()
        in {"PENDING_MIGRATION", "MISSING_FILE"}
        and quitar_www(str(dominio or "")).strip()
    }

    def normalizar_dominios(valores: Any) -> set[str]:
        return {
            quitar_www(str(valor or "")).strip().lower()
            for valor in valores
            if quitar_www(str(valor or "")).strip()
        }

    dominios_validados = normalizar_dominios(
        progreso.get("scrapers_validados", [])
    ) - dominios_pendientes_migracion - dominios_revalidados
    # "saltados" es una marca heredada sin escritores en el flujo actual.
    # Una migración pendiente o cuarentena revalidada puede superar esa marca;
    # completados y descartados siguen siendo estados terminales.
    dominios_saltados_legacy = normalizar_dominios(
        progreso.get("saltados", [])
    ) - dominios_pendientes_migracion - dominios_revalidados

    ya_procesadas = (
        dominios_validados
        | dominios_saltados_legacy
        | normalizar_dominios(progreso.get("completados", []))
        | normalizar_dominios(progreso.get("descartados_triaje", []))
        | normalizar_dominios((progreso.get("scrapers_cuarentena") or {}).keys())
        | dominios_bloqueados_reintento
    )
    cola_internacional = progreso.setdefault("cola_internacional", [])
    cola_revision = progreso.setdefault("cola_revision_mercado", [])
    clasificaciones = progreso.setdefault("mercados_tiendas", {})
    evaluadas: List[Tuple[int, str, Dict[str, Any]]] = []
    conteo_mercados = {"AR": 0, "INTERNACIONAL": 0, "UNKNOWN": 0}
    mapa = cargar_mapa_mercados(remoto=True)
    if dominios_bloqueados_reintento:
        print(
            f"[TRIAJE] {len(dominios_bloqueados_reintento)} tiendas pausadas por "
            "backoff de migración tras fallos; se liberan al vencer el plazo "
            "o cambiar la huella del motor.",
            flush=True,
        )

    def agregar_unico(lista: List[str], dominio: str) -> None:
        if dominio not in lista:
            lista.append(dominio)

    def quitar_de_lista(lista: List[str], dominio: str) -> List[str]:
        return [d for d in lista if quitar_www(str(d)) != dominio]

    for tienda in todas_tiendas:
        dominio = quitar_www(tienda["dominio"])
        estado = str(tienda.get("estado_mercado") or "").upper()
        fuente_clasif = str(tienda.get("fuente_mercado") or "")
        hint = str(tienda.get("mercado") or "") if (
            estado in {"AR_ACTIVO", "INTERNACIONAL"}
            and fuente_clasif in {"evidencia_html", "tld", "manual", "registro_verificado"}
        ) else ""
        clasif = clasificar_dominio(dominio, mapa, mercado_hint=hint)
        tienda.update({
            "mercado": clasif["mercado"],
            "estado_mercado": clasif["estado"],
            "confianza_mercado": clasif["confianza"],
            "fuente_mercado": clasif["fuente"],
            "evidencias_mercado": clasif["evidencias"],
        })
        clasificaciones[dominio] = {
            "mercado": clasif["mercado"],
            "estado": clasif["estado"],
            "confianza": clasif["confianza"],
            "fuente": clasif["fuente"],
            "evidencias": clasif["evidencias"],
        }
        conteo_mercados[clasif["mercado"] if clasif["mercado"] in {"AR", "UNKNOWN"} else "INTERNACIONAL"] += 1

        if clasif["mercado"] != "AR":
            if clasif["mercado"] == "UNKNOWN":
                cola_internacional[:] = quitar_de_lista(cola_internacional, dominio)
                agregar_unico(cola_revision, dominio)
            else:
                cola_revision[:] = quitar_de_lista(cola_revision, dominio)
                agregar_unico(cola_internacional, dominio)
            nueva_cola = quitar_de_lista(progreso.setdefault("cola_ejecucion", []), dominio)
            if nueva_cola != progreso["cola_ejecucion"]:
                progreso["cola_ejecucion"] = nueva_cola
            cambio_prog = True
            continue

        cola_internacional[:] = quitar_de_lista(cola_internacional, dominio)
        cola_revision[:] = quitar_de_lista(cola_revision, dominio)
        if dominio in ya_procesadas:
            continue
        sc, motivo = calcular_score_conveniencia(tienda, memoria)
        if sc < 0:
            agregar_unico(progreso.setdefault("descartados_triaje", []), dominio)
            cambio_prog = True
            continue
        evaluadas.append((sc, motivo, tienda))

    if cambio_prog:
        guardar_progreso(progreso, sync_nube=True)

    print(
        "[MERCADOS] Clasificación de tiendas: "
        f"AR={conteo_mercados['AR']} | "
        f"Internacionales={conteo_mercados['INTERNACIONAL']} | "
        f"Revisión={conteo_mercados['UNKNOWN']} | "
        f"Total={sum(conteo_mercados.values())}.",
        flush=True,
    )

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
