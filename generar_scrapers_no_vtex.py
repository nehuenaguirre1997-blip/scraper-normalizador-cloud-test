from __future__ import annotations

import json
import os
import sys
import time
import warnings
from typing import Any, Dict

from bs4 import XMLParsedAsHTMLWarning

from config import EXIT_CODE_INCIDENTE_SCRAPER, INCIDENTE_FILE, OUT_DIR
from core.generation_backoff import limpiar_bloqueo_generacion
from core.memoria_evolutiva import (cargar_progreso, guardar_progreso, respaldar_todos_los_estados_cloud, registrar_error_recurrente)
from core.pipeline_continuation import actualizar_estado_generacion
from core.procesos import (
    gestionar_cola_slots,
    quitar_www,
    slug_dominio,
    validar_contrato_scraper_generado,
)
from core.supabase_sync import respaldar_scrapers_generados_cloud
from core.tiempo_cloud import debe_iniciar_cierre_limpio, resumen_tiempo
from generador.radiografia import extraer_radiografia_pagina, registrar_fallo_sensor
from generador.sintetizador import cargar_memoria_patrones, generar_codigo_scraper
from generador.triaje import (
    cargar_datos_entrada,
    cargar_reporte,
    guardar_reporte,
    normalizar_tiendas_entrada,
    obtener_pendientes_ordenadas,
)
from generador.validador import (
    MIN_PRODUCTOS_VALIDACION,
    eliminar_archivo_seguro,
    evolucionar_tras_exito,
    promover_y_lanzar_scraper,
    validar_scraper_en_vivo,
    verificar_almacen_productos_sqlite,
    requiere_regeneracion_por_contrato_sqlite,
)

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

MIN_URLS_ESTIMADAS_CONVENIENCIA = 25
MAX_INTENTOS_INTERNOS = 2
PAUSA_ENTRE_TIENDAS = 1.2


def registrar_incidente_y_salir(
    dominio: str,
    archivo_scraper: str,
    url_muestra: str,
    error_detalle: str,
    radiografia: Dict[str, Any],
    logs_ejecucion: str = "",
) -> None:
    incidente = {
        "dominio": dominio,
        "archivo_scraper": archivo_scraper,
        "url_muestra": url_muestra,
        "error_detalle": error_detalle,
        "logs_ejecucion": logs_ejecucion[-1800:],
        "radiografia_compacta": radiografia,
    }
    # El Guardián reinicia el worker tras este incidente. Persistir el backlog
    # antes de salir evita que la próxima corrida crea que terminó la generación.
    guardar_progreso(cargar_progreso(), sync_nube=True)
    with open(INCIDENTE_FILE, "w", encoding="utf-8") as f:
        json.dump(incidente, f, ensure_ascii=False, indent=2)
    sys.exit(EXIT_CODE_INCIDENTE_SCRAPER)


def main() -> None:
    modo_auto = "--auto" in sys.argv
    os.makedirs(OUT_DIR, exist_ok=True)

    data = cargar_datos_entrada()
    memoria = cargar_memoria_patrones()
    todas_tiendas = normalizar_tiendas_entrada(data)
    if not todas_tiendas:
        progreso = cargar_progreso()
        actualizar_estado_generacion(progreso, 0)
        guardar_progreso(progreso, sync_nube=True)
        print("No se encontraron tiendas NO-VTEX en el JSON.", flush=True)
        return

    gestionar_cola_slots()
    pendientes = obtener_pendientes_ordenadas(todas_tiendas, memoria)
    if not pendientes:
        progreso = cargar_progreso()
        actualizar_estado_generacion(progreso, 0)
        guardar_progreso(progreso, sync_nube=True)
        print("Todas las tiendas NO-VTEX convenientes ya fueron procesadas.", flush=True)
        return

    # Conservar el total original para que el corte incluya también las tiendas
    # que puedan quedar fuera de un lote interactivo.
    total_pendientes_generacion = len(pendientes)
    progreso = cargar_progreso()
    actualizar_estado_generacion(progreso, total_pendientes_generacion)
    guardar_progreso(progreso, sync_nube=True)

    if not modo_auto:
        limite_str = input(f"Hay {len(pendientes)} tiendas convenientes. ¿Cuántas procesar? [Enter = todas]: ").strip()
        if limite_str.isdigit():
            pendientes = pendientes[: int(limite_str)]

    reporte = cargar_reporte()

    for idx, (sc_tienda, motivo_sc, tienda) in enumerate(pendientes, 1):
        progreso = cargar_progreso()
        dom = tienda["dominio"]
        restantes_generacion = max(0, total_pendientes_generacion - idx + 1)
        actualizar_estado_generacion(progreso, restantes_generacion, dominio_actual=dom)
        guardar_progreso(progreso, sync_nube=False)

        if debe_iniciar_cierre_limpio():
            print(f"\n[CORTE PREVENTIVO] Deteniendo generación limpiamente ({resumen_tiempo()}).", flush=True)
            guardar_progreso(progreso, sync_nube=True)
            guardar_reporte(reporte)
            respaldar_scrapers_generados_cloud()
            respaldar_todos_los_estados_cloud()
            return

        gestionar_cola_slots()
        plat = str(tienda.get("plataforma", "Desconocida"))
        slug = slug_dominio(dom)
        ruta_scraper = os.path.join(OUT_DIR, f"scraper_{slug}.py")

        print("\n" + "=" * 78, flush=True)
        print(f"[{idx}/{len(pendientes)}] {dom} ({plat}) | Score: {sc_tienda} ({motivo_sc})", flush=True)
        print("=" * 78, flush=True)

        try:
            url_muestra, html_muestra, radiografia = extraer_radiografia_pagina(tienda)
        except Exception as e_rad:
            err_txt = str(e_rad)
            if "Timeout" in err_txt or "timed out" in err_txt:
                print(f"  [OMITIDA TEMPORAL] Timeout descargando muestra ({err_txt[:120]})", flush=True)
            else:
                print(f"  [DESCARTADA TRIAJE] Error descargando muestra ({err_txt[:160]})", flush=True)
                progreso["descartados_triaje"].append(dom)
                guardar_progreso(progreso, sync_nube=True)
            continue

        sm_info = radiografia.get("sitemap_info", {})
        urls_sm = int(sm_info.get("total_urls_estimadas_sitemap", 0))
        links_int = len(radiografia.get("links_internos_muestra", []))
        n_muestras = len(tienda.get("urls_muestra") or [])
        if 0 < urls_sm < MIN_URLS_ESTIMADAS_CONVENIENCIA and links_int < 12 and n_muestras < 3:
            print(f"  [DESCARTADA TRIAJE] Catálogo chico (sitemap={urls_sm}, links={links_int})", flush=True)
            progreso["descartados_triaje"].append(dom)
            guardar_progreso(progreso, sync_nube=True)
            continue

        retest_parche = False
        if os.path.exists(ruta_scraper) and os.path.exists(INCIDENTE_FILE):
            with open(INCIDENTE_FILE, "r", encoding="utf-8") as f:
                inc_prev = json.load(f)
            if inc_prev.get("dominio") == dom:
                retest_parche = True
                eliminar_archivo_seguro(INCIDENTE_FILE)

        estrategia_actual = "Parche aplicado por Guardián"
        analisis_actual = "Validado tras autorreparación"
        intentos_usados = 1
        duracion_ok = 0

        if retest_parche:
            print("  -> Re-testeando scraper parcheado por Guardián...", flush=True)
            ok, msg, muestras_db, logs_run, duracion_ok = validar_scraper_en_vivo(
                ruta_scraper, slug, url_muestra, html_muestra, radiografia.get("ean_esperado_muestra_1"), contexto_respuesta=radiografia
            )
            if not ok and requiere_regeneracion_por_contrato_sqlite(msg):
                # El parche heredado no puede corregir de forma fiable una incompatibilidad
                # estructural del almacén: regenerar con Gemini y validar el contrato completo.
                retest_parche = False
                print(
                    f"  [MIGRACIÓN SQLITE] {msg} | se regenera el scraper desde radiografía.",
                    flush=True,
                )

        if not retest_parche:
            ok, msg, muestras_db, logs_run = False, "", [], ""
            for intento in range(1, MAX_INTENTOS_INTERNOS + 1):
                if debe_iniciar_cierre_limpio():
                    guardar_progreso(progreso, sync_nube=True)
                    respaldar_scrapers_generados_cloud()
                    respaldar_todos_los_estados_cloud()
                    return

                intentos_usados = intento
                feedback = "" if intento == 1 else f"{msg}\nLOGS:\n{logs_run[-900:]}"
                print(f"  -> Generando scraper (intento {intento}/{MAX_INTENTOS_INTERNOS})...", flush=True)

                try:
                    est, ana, codigo, modelo_usado = generar_codigo_scraper(radiografia, feedback_error=feedback)
                except ValueError as e_syn:
                    msg = f"Error de sintaxis en código generado: {e_syn}. No uses ':=' ni asignaciones encadenadas."
                    logs_run = ""
                    error_key = registrar_error_recurrente(
                        plat, dom, msg,
                        prevencion="Corregir sintaxis Python y volver a compilar antes de ejecutar.",
                    )
                    registrar_fallo_sensor(plat, error_key, msg)
                    print(f"     [FALLÓ {intento}/{MAX_INTENTOS_INTERNOS}] [{error_key}] {msg}", flush=True)
                    continue
                except RuntimeError as e_api:
                    msg = f"Fallo temporal de API Gemini: {e_api}"
                    logs_run = ""
                    print(f"     [ESPERA API {intento}/{MAX_INTENTOS_INTERNOS}] {str(e_api)[:140]}", flush=True)
                    time.sleep(8)
                    continue

                ok_store, msg_store = verificar_almacen_productos_sqlite(
                    codigo,
                    filename=f"<{slug}>",
                )
                if not ok_store:
                    msg = msg_store
                    logs_run = ""
                    error_key = registrar_error_recurrente(
                        plat,
                        dom,
                        msg,
                        prevencion=(
                            "Importar AlmacenProductosSQLite, inicializarlo una sola vez "
                            "y guardar los EAN con almacen_productos.guardar(item). "
                            "No escribir directamente en la tabla productos."
                        ),
                    )
                    registrar_fallo_sensor(plat, error_key, msg)
                    print(
                        f"     [FALLÓ {intento}/{MAX_INTENTOS_INTERNOS}] "
                        f"[{error_key}] {msg}",
                        flush=True,
                    )
                    continue

                estrategia_actual = f"{est} [{modelo_usado}]"
                analisis_actual = ana
                with open(ruta_scraper, "w", encoding="utf-8") as f:
                    f.write(codigo)

                print(f"  -> Validando >= {MIN_PRODUCTOS_VALIDACION} productos + paginación...", flush=True)
                ok, msg, muestras_db, logs_run, duracion_ok = validar_scraper_en_vivo(
                    ruta_scraper, slug, url_muestra, html_muestra, radiografia.get("ean_esperado_muestra_1"), contexto_respuesta=radiografia
                )
                if ok:
                    print(f"     [VALIDADO] {msg}", flush=True)
                    break
                error_key = registrar_error_recurrente(
                    plat, dom, msg,
                    prevencion=f"Aplicar corrección guiada por radiografía y memoria; volver a validar EAN {radiografia.get('ean_esperado_muestra_1')}.",
                )
                registrar_fallo_sensor(plat, error_key, msg)
                print(f"     [FALLÓ {intento}/{MAX_INTENTOS_INTERNOS}] [{error_key}] {msg}", flush=True)

        if not ok:
            # La ruta de re-test del Guardián no pasa por el bucle de intentos normal.
            if retest_parche:
                error_key = registrar_error_recurrente(
                    plat, dom, msg,
                    prevencion=f"No repetir el último parche sin nueva evidencia; revisar radiografía y validar EAN {radiografia.get('ean_esperado_muestra_1')}.",
                )
                registrar_fallo_sensor(plat, error_key, msg)
                print(f"  [MEMORIA] Error persistido: {error_key} para {plat}.", flush=True)
            print(f"  [ESCALANDO AL GUARDIÁN] {msg}", flush=True)
            registrar_incidente_y_salir(dom, ruta_scraper, url_muestra, msg, radiografia, logs_run)

        candidato_aprendizaje = evolucionar_tras_exito(
            dom, plat, estrategia_actual, ruta_scraper, duracion_ok, intentos_usados,
            retest_parche, productos_prueba=len(muestras_db), url_muestra=url_muestra,
        )

        # validar_scraper_en_vivo ya exigió el contrato completo. Reconciliar
        # también el estado persistido de migración ANTES de intentar el launch:
        # si no hay slots libres, el launcher encola y no ejecuta su gate AST.
        progreso = cargar_progreso()
        contrato_ok, motivo_contrato, cambio_contrato = validar_contrato_scraper_generado(
            progreso,
            dom,
            ruta_scraper,
        )
        if not contrato_ok:
            registrar_incidente_y_salir(
                dom,
                ruta_scraper,
                url_muestra,
                f"CONTRACT_REVALIDATION_FAILED: {motivo_contrato}",
                radiografia,
                logs_run,
            )
        cambio_backoff = limpiar_bloqueo_generacion(progreso, dom)
        if cambio_contrato or cambio_backoff:
            guardar_progreso(progreso, sync_nube=True)

        info_ejec = promover_y_lanzar_scraper(
            dom, slug, learning_candidate=candidato_aprendizaje
        )
        # Si no hay slots, el candidato queda asociado al dominio en la cola.
        # Recargar evita pisarlo con el snapshot de progreso anterior al lanzamiento.
        progreso = cargar_progreso()
        respaldar_scrapers_generados_cloud()
        print(f"  -> [EJECUCIÓN] {info_ejec}", flush=True)

        dom_limpio = quitar_www(dom)
        migraciones_actuales = progreso.get("scrapers_migracion_contrato") or {}
        migracion_actual = next(
            (
                registro for clave, registro in migraciones_actuales.items()
                if quitar_www(str(clave or "")).strip().lower() == dom_limpio
                and isinstance(registro, dict)
            ),
            None,
        ) if isinstance(migraciones_actuales, dict) else None
        if not isinstance(migracion_actual, dict) or str(
            migracion_actual.get("status") or ""
        ).upper() not in {"PENDING_MIGRATION", "MISSING_FILE"}:
            limpiar_bloqueo_generacion(progreso, dom_limpio)
        validados = progreso.setdefault("scrapers_validados", [])
        if dom_limpio not in {quitar_www(d) for d in validados}:
            validados.append(dom_limpio)
        if dom_limpio not in progreso.get("cola_ejecucion", []):
            progreso.setdefault("cola_ejecucion", []).append(dom_limpio)
        guardar_progreso(progreso, sync_nube=True)

        reporte.append(
            {
                "dominio": dom,
                "plataforma": plat,
                "score_conveniencia": sc_tienda,
                "archivo_scraper": ruta_scraper,
                "estrategia": estrategia_actual,
                "analisis": analisis_actual,
                "productos_prueba": len(muestras_db),
                "ejecucion": info_ejec,
            }
        )
        guardar_reporte(reporte)

        if idx < len(pendientes):
            time.sleep(PAUSA_ENTRE_TIENDAS)

    progreso = cargar_progreso()
    # En modo interactivo pueden quedar tiendas fuera del lote elegido.
    no_seleccionadas = max(0, total_pendientes_generacion - len(pendientes))
    actualizar_estado_generacion(progreso, no_seleccionadas)
    guardar_progreso(progreso, sync_nube=True)
    print(
        "\nTodas las tiendas seleccionadas fueron procesadas. "
        f"Pendientes de generación={no_seleccionadas}.",
        flush=True,
    )


if __name__ == "__main__":
    main()