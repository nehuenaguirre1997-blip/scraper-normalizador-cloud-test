import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import memoria_evolutiva, procesos, scraper_runner
from core.scraper_telemetria import (
    cargar_evidencias_html,
    contar_productos_validos_desde_rowid,
    es_candidata_producto,
    evaluar_rendimiento_intento,
    reiniciar_historial_urls_para_corrida,
)
from supervisor.auditor_vivo import diagnosticar_terminales, _reiniciar_contadores_si_cambio_motor
from supervisor.reparador import probar_extractor_con_evidencia


class ScraperObservabilityTests(unittest.TestCase):
    def test_empty_completed_crawl_is_detected_even_with_historical_products(self):
        estado = {
            "status": "completed",
            "exit_code": 0,
            "db_inicio": {"productos": 12, "urls_visitadas": 100},
            "db_fin": {"productos": 12, "urls_visitadas": 190},
            "http": {"requests": 95, "http_2xx": 92, "http_4xx": 3},
            "progreso_scraper": {"guardadas": 0, "visitadas": 90},
        }
        resultado = evaluar_rendimiento_intento(estado)
        self.assertEqual(resultado["productos_delta"], 0)
        self.assertEqual(resultado["urls_delta"], 90)
        self.assertEqual(resultado["anomalia"], "COMPLETED_WITHOUT_PRODUCTS")

    def test_positive_guardadas_counter_does_not_mask_zero_database_growth(self):
        estado = {
            "status": "completed",
            "exit_code": 0,
            "db_inicio": {"productos": 12, "urls_visitadas": 100},
            "db_fin": {"productos": 12, "urls_visitadas": 190},
            "http": {"requests": 95},
            "progreso_scraper": {"guardadas": 17, "visitadas": 90},
        }
        resultado = evaluar_rendimiento_intento(estado)
        self.assertEqual(resultado["productos_delta"], 0)
        self.assertEqual(resultado["anomalia"], "COMPLETED_WITHOUT_PRODUCTS")

    def test_active_scraper_zero_sqlite_growth_is_detected_despite_guardadas_log(self):
        estado = {
            "domain": "store.example.com.ar",
            "attempt_id": "try-running-1",
            "status": "running",
            "db_inicio": {"productos": 12, "urls_visitadas": 100},
            "http": {"requests": 85, "http_2xx": 85},
            "progreso_scraper": {"guardadas": 20, "visitadas": 80},
        }
        stats = {
            "existe": True,
            "total": 12,
            "visitadas": 180,
            "segundos_sin_escribir": 1,
            "marcas_genericas": 0,
        }
        with patch("supervisor.auditor_vivo.ultimo_estado_por_dominio", return_value={
            "store.example.com.ar": estado
        }), patch("supervisor.auditor_vivo.inspeccionar_db_solo_lectura", return_value=stats):
            reporte = diagnosticar_terminales({"store.example.com.ar": 123}, {})
        self.assertEqual(len(reporte), 1)
        self.assertIn("CERO_GUARDADAS_EN_CORRIDA", reporte[0]["anomalia"])
        self.assertEqual(reporte[0]["productos_delta"], 0)


    def test_raw_row_growth_with_zero_valid_products_is_a_failure(self):
        estado = {
            "status": "completed",
            "exit_code": 0,
            "db_inicio": {"productos": 12, "urls_visitadas": 100, "rowid_max": 50},
            "db_fin": {
                "productos": 237,
                "urls_visitadas": 420,
                "productos_ingesta_validos_nuevos": 0,
                "productos_catalogo_validos_nuevos": 0,
                "productos_rechazados_ingesta_nuevos": 225,
            },
            "http": {"requests": 420, "http_2xx": 400},
            "progreso_scraper": {"guardadas": 225, "visitadas": 320},
        }
        resultado = evaluar_rendimiento_intento(estado)
        self.assertEqual(resultado["productos_delta"], 225)
        self.assertEqual(resultado["productos_validos_delta"], 0)
        self.assertEqual(resultado["anomalia"], "COMPLETED_WITHOUT_VALID_PRODUCTS")

    def test_valid_ingestion_counter_only_counts_new_valid_rowids(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "datos_store.db")
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE productos (ean TEXT, nombre TEXT, marca TEXT, "
                "cat1 TEXT, cat2 TEXT, precio REAL, url TEXT)"
            )
            conn.execute(
                "INSERT INTO productos VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "4006381333931",
                    "Set de arte Kurecolor con lápices",
                    "Kurecolor",
                    "ARTISTICA",
                    "LAPICES Y MARCADORES ARTISTICOS",
                    1200,
                    "https://store.example.com.ar/producto/set-arte",
                ),
            )
            conn.commit()
            rowid_base = conn.execute("SELECT MAX(rowid) FROM productos").fetchone()[0]
            conn.executemany(
                "INSERT INTO productos VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "4006381333931",
                        "Set de arte Kurecolor con lápices",
                        "Kurecolor",
                        "ARTISTICA",
                        "LAPICES Y MARCADORES ARTISTICOS",
                        1200,
                        "https://store.example.com.ar/producto/set-arte",
                    ),
                    (
                        "4006381333932",
                        "Producto con EAN inválido",
                        "Marca Comercial",
                        "ARTISTICA",
                        "OTROS",
                        1200,
                        "https://store.example.com.ar/producto/otro",
                    ),
                ],
            )
            conn.commit()
            conn.close()

            resultado = contar_productos_validos_desde_rowid(
                db,
                rowid_base,
                dominio_origen="store.example.com.ar",
            )
            self.assertEqual(resultado["filas_nuevas_evaluadas"], 2)
            self.assertEqual(resultado["productos_ingesta_validos_nuevos"], 1)
            self.assertEqual(resultado["productos_rechazados_ingesta_nuevos"], 1)
            self.assertEqual(resultado["productos_catalogo_validos_nuevos"], 1)

    def test_product_candidate_classifier_rejects_non_product_routes(self):
        self.assertTrue(
            es_candidata_producto(
                "https://store.example.com.ar/producto/kit-escolar",
                product_jsonld=1,
                ean_like_values=1,
                h1="Kit escolar",
                http_status=200,
            )
        )
        for url in (
            "https://store.example.com.ar/my-account/",
            "https://store.example.com.ar/contacto/",
            "https://store.example.com.ar/ofertas/",
            "https://store.example.com.ar/hola-mundo/",
            "https://store.example.com.ar/",
        ):
            with self.subTest(url=url):
                self.assertFalse(
                    es_candidata_producto(
                        url,
                        product_jsonld=0,
                        ean_like_values=2,
                        h1="Página con un número EAN en el texto",
                        http_status=200,
                    )
                )

    def test_intentional_supervisor_interruption_is_not_extraction_failure(self):
        estado = {
            "status": "interrupted",
            "exit_code": 143,
            "db_inicio": {"productos": 5, "urls_visitadas": 30},
            "db_fin": {"productos": 5, "urls_visitadas": 30},
            "http": {"requests": 0},
            "error": "SIGTERM from supervisor",
        }
        resultado = evaluar_rendimiento_intento(estado)
        self.assertEqual(resultado["anomalia"], "")

    def test_runtime_http_failure_is_classified(self):
        estado = {
            "status": "failed",
            "exit_code": 1,
            "db_inicio": {"productos": 0, "urls_visitadas": 0},
            "db_fin": {"productos": 0, "urls_visitadas": 2},
            "http": {"requests": 3, "http_403": 3},
        }
        self.assertEqual(evaluar_rendimiento_intento(estado)["anomalia"], "SCRAPER_EXIT_ERROR")

    def test_visited_history_reset_preserves_existing_products(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "datos_store.db")
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE productos (ean TEXT PRIMARY KEY, nombre TEXT)")
            conn.execute("INSERT INTO productos VALUES ('4006381333931', 'Producto')")
            conn.execute("CREATE TABLE urls_visitadas (url TEXT PRIMARY KEY)")
            conn.executemany(
                "INSERT INTO urls_visitadas VALUES (?)",
                [("https://store.example.com.ar/cat/a",), ("https://store.example.com.ar/p/a",)],
            )
            conn.commit()
            conn.close()

            eliminadas = reiniciar_historial_urls_para_corrida(db)

            conn = sqlite3.connect(db)
            productos = conn.execute("SELECT COUNT(*) FROM productos").fetchone()[0]
            visitadas = conn.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0]
            conn.close()
            self.assertEqual(eliminadas, 2)
            self.assertEqual(productos, 1)
            self.assertEqual(visitadas, 0)

    def test_html_evidence_loader_reads_saved_product_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            intento = Path(tmp) / "telemetria_scrapers" / "run-123" / "store_example_com_ar" / "try-1"
            intento.mkdir(parents=True)
            (intento / "pagina_01.html").write_text(
                "<html><body><h1>Producto real</h1></body></html>",
                encoding="utf-8",
            )
            estado = {
                "domain": "store.example.com.ar",
                "attempt_id": "try-1",
                "started_at": "2026-12-16T00:00:00+00:00",
                "status": "completed",
                "snapshots": [{
                    "file": "pagina_01.html",
                    "url": "https://store.example.com.ar/producto/1",
                    "http_status": 200,
                    "content_type": "text/html",
                    "product_candidate": True,
                    "product_jsonld": 1,
                }],
            }
            (intento / "estado.json").write_text(json.dumps(estado), encoding="utf-8")
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-123"}):
                evidencia = cargar_evidencias_html(
                    "store.example.com.ar",
                    base_dir=tmp,
                    max_archivos=2,
                    solo_candidatas_producto=True,
                )
            self.assertEqual(len(evidencia), 1)
            self.assertIn("Producto real", evidencia[0]["html"])
            self.assertTrue(evidencia[0]["product_candidate"])

    def test_parser_smoke_test_requires_a_real_valid_product(self):
        with tempfile.TemporaryDirectory() as tmp:
            scraper = os.path.join(tmp, "scraper_store.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write(
                    "def extraer_producto(url, html):\n"
                    "    return {'ean': '4006381333931', 'nombre': 'Auriculares Bluetooth Modelo X', "
                    "'marca': 'Sony', 'cat1': 'Electrónica', 'cat2': 'Audio', 'url': url}\n"
                )
            evidencia = [{
                "url": "https://store.example.com.ar/producto/auriculares",
                "html": "<html><h1>Auriculares Bluetooth Modelo X</h1></html>",
                "product_candidate": True,
                "product_jsonld": 1,
                "ean_like_values": 1,
                "h1": "Auriculares Bluetooth Modelo X",
                "http_status": 200,
            }]
            resultado = probar_extractor_con_evidencia(
                scraper,
                "store.example.com.ar",
                evidencia,
            )
            self.assertTrue(resultado["evaluado"])
            self.assertTrue(resultado["ok"])
            self.assertEqual(resultado["productos_validos"], 1)

    def test_auditor_detects_completed_scraper_absent_from_active_pid_map(self):
        estado = {
            "domain": "store.example.com.ar",
            "attempt_id": "try-123",
            "status": "completed",
            "exit_code": 0,
            "db_inicio": {"productos": 8, "urls_visitadas": 20},
            "db_fin": {"productos": 8, "urls_visitadas": 100},
            "http": {"requests": 88, "http_2xx": 86, "http_403": 2},
            "progreso_scraper": {"guardadas": 0, "visitadas": 80},
        }
        stats = {
            "existe": True,
            "total": 8,
            "visitadas": 100,
            "segundos_sin_escribir": 1,
            "marcas_genericas": 0,
        }
        with patch("supervisor.auditor_vivo.ultimo_estado_por_dominio", return_value={
            "store.example.com.ar": estado
        }), patch("supervisor.auditor_vivo.inspeccionar_db_solo_lectura", return_value=stats):
            reporte = diagnosticar_terminales({}, {})
        self.assertEqual(len(reporte), 1)
        self.assertIn("COMPLETED_WITHOUT_PRODUCTS", reporte[0]["anomalia"])
        self.assertEqual(reporte[0]["attempt_id"], "try-123")

    def test_quarantine_is_persisted_and_removes_store_from_execution_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "progreso.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({
                    "scrapers_validados": ["store.example.com.ar"],
                    "cola_ejecucion": ["store.example.com.ar", "other.example.com.ar"],
                    "scrapers_cuarentena": {},
                }, f)
            with patch.object(memoria_evolutiva, "PROGRESO_FILE", path), \
                 patch.object(memoria_evolutiva, "sincronizar_aprendizaje_desde_cloud"), \
                 patch.object(memoria_evolutiva, "guardar_estado_cloud"), \
                 patch.object(memoria_evolutiva, "calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v1"):
                registro = memoria_evolutiva.marcar_scraper_en_cuarentena(
                    "www.store.example.com.ar",
                    "Dos reparaciones fallidas",
                    {"productos_delta": 0},
                )
                progreso = memoria_evolutiva.cargar_progreso()
            self.assertEqual(registro["motivo"], "Dos reparaciones fallidas")
            self.assertEqual(registro["engine_fingerprint"], "sha256:engine-v1")
            self.assertEqual(progreso["cola_ejecucion"], ["other.example.com.ar"])
            self.assertIn("store.example.com.ar", progreso["scrapers_cuarentena"])

    def test_quarantine_removes_stale_entry_from_execution_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            dominio = "store.example.com.ar"
            scraper = os.path.join(tmp, f"scraper_{procesos.slug_dominio(dominio)}.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write("# validated scraper")
            progreso = {
                "scrapers_validados": [dominio],
                "cola_ejecucion": [dominio],
                "saltados": [],
                "descartados_triaje": [],
                "scrapers_cuarentena": {
                    dominio: {"engine_fingerprint": "sha256:engine-v1"}
                },
            }
            with patch("core.procesos.OUT_DIR", tmp), \
                 patch("core.procesos.cargar_progreso", return_value=progreso), \
                 patch("core.procesos.guardar_progreso") as guardar, \
                 patch("core.procesos.obtener_scrapers_activos", return_value={}), \
                 patch("core.procesos.calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v1"), \
                 patch("core.procesos.cargar_mapa_mercados", return_value={}), \
                 patch("core.procesos.clasificar_dominio", return_value={"mercado": "AR", "estado": "AR_ACTIVO"}):
                resultado = procesos.encolar_scrapers_validados_pendientes()
            self.assertEqual(resultado["en_cuarentena"], 1)
            self.assertEqual(resultado["revalidaciones_por_motor"], 0)
            self.assertEqual(resultado["encolados"], 0)
            self.assertFalse(progreso["cola_ejecucion"])
            self.assertIn(dominio, progreso["scrapers_cuarentena"])
            guardar.assert_called_once()

    def test_queue_keeps_quarantine_blocked_when_shared_engine_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            scraper = os.path.join(tmp, "scraper_store_example_com_ar.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write("# validated scraper")
            progreso = {
                "scrapers_validados": ["store.example.com.ar"],
                "cola_ejecucion": [],
                "saltados": [],
                "descartados_triaje": [],
                "scrapers_cuarentena": {
                    "store.example.com.ar": {
                        "motivo": "no extrae productos",
                        "engine_fingerprint": "sha256:engine-v1",
                    }
                },
            }
            with patch("core.procesos.OUT_DIR", tmp), \
                 patch("core.procesos.cargar_progreso", return_value=progreso), \
                 patch("core.procesos.guardar_progreso") as guardar, \
                 patch("core.procesos.obtener_scrapers_activos", return_value={}), \
                 patch("core.procesos.calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v1"), \
                 patch("core.procesos.cargar_mapa_mercados", return_value={}), \
                 patch("core.procesos.clasificar_dominio", return_value={"mercado": "AR", "estado": "AR_ACTIVO"}):
                resultado = procesos.encolar_scrapers_validados_pendientes()
            self.assertEqual(resultado["en_cuarentena"], 1)
            self.assertEqual(resultado["revalidaciones_por_motor"], 0)
            self.assertEqual(resultado["encolados"], 0)
            self.assertEqual(progreso["cola_ejecucion"], [])
            guardar.assert_not_called()

    def test_engine_change_revalidates_only_bounded_quarantine_batch_and_preserves_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            dominios = [
                "store-one.example.com.ar",
                "store-two.example.com.ar",
                "store-three.example.com.ar",
            ]
            for dominio in dominios:
                slug = procesos.slug_dominio(dominio)
                with open(os.path.join(tmp, f"scraper_{slug}.py"), "w", encoding="utf-8") as f:
                    f.write("# validated scraper")

            progreso = {
                "scrapers_validados": dominios,
                "cola_ejecucion": [],
                "saltados": [],
                "descartados_triaje": [],
                "scrapers_cuarentena": {
                    dominio: {
                        "motivo": "dos intentos de reparación fallidos",
                        "engine_fingerprint": "sha256:engine-v1",
                        "actualizado_en": "2026-12-20T10:00:00Z",
                        "detalles": {"urls_delta": 40},
                    }
                    for dominio in dominios
                },
                "scrapers_reparaciones": {
                    dominio: {
                        "fallos_consecutivos": 2,
                        "cuarentena_recomendada": True,
                        "pendiente_verificacion": True,
                    }
                    for dominio in dominios
                },
            }

            with patch("core.procesos.OUT_DIR", tmp), \
                 patch("core.procesos.MAX_REVALIDACIONES_CUARENTENA_POR_WORKFLOW", 2), \
                 patch("core.procesos.cargar_progreso", return_value=progreso), \
                 patch("core.procesos.guardar_progreso") as guardar, \
                 patch("core.procesos.obtener_scrapers_activos", return_value={}), \
                 patch("core.procesos.calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v2"), \
                 patch("core.procesos.cargar_mapa_mercados", return_value={}), \
                 patch("core.procesos.clasificar_dominio", return_value={"mercado": "AR", "estado": "AR_ACTIVO"}):
                resultado = procesos.encolar_scrapers_validados_pendientes()

            self.assertEqual(resultado["revalidaciones_por_motor"], 2)
            self.assertEqual(resultado["encolados"], 2)
            self.assertEqual(resultado["en_cuarentena"], 1)
            self.assertEqual(progreso["cola_ejecucion"], dominios[:2])
            self.assertEqual(set(progreso["scrapers_cuarentena"]), {dominios[2]})
            self.assertEqual(len(progreso["scrapers_cuarentena_historial"]), 2)
            for dominio in dominios[:2]:
                reparacion = progreso["scrapers_reparaciones"][dominio]
                self.assertEqual(reparacion["fallos_consecutivos"], 0)
                self.assertFalse(reparacion["cuarentena_recomendada"])
                self.assertEqual(reparacion["revalidacion_motor_fingerprint"], "sha256:engine-v2")
            self.assertEqual(progreso["scrapers_reparaciones"][dominios[2]]["fallos_consecutivos"], 2)
            guardar.assert_called_once()

    def test_quarantined_non_ar_store_is_not_revalidated_by_engine_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            dominio = "store.example.com"
            scraper = os.path.join(tmp, f"scraper_{procesos.slug_dominio(dominio)}.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write("# validated scraper")
            progreso = {
                "scrapers_validados": [dominio],
                "cola_ejecucion": [],
                "saltados": [],
                "descartados_triaje": [],
                "cola_internacional": [],
                "cola_revision_mercado": [],
                "mercados_tiendas": {},
                "scrapers_cuarentena": {
                    dominio: {"engine_fingerprint": "sha256:engine-v1"}
                },
            }
            with patch("core.procesos.OUT_DIR", tmp), \
                 patch("core.procesos.cargar_progreso", return_value=progreso), \
                 patch("core.procesos.guardar_progreso") as guardar, \
                 patch("core.procesos.obtener_scrapers_activos", return_value={}), \
                 patch("core.procesos.calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v2"), \
                 patch("core.procesos.cargar_mapa_mercados", return_value={}), \
                 patch("core.procesos.clasificar_dominio", return_value={
                     "mercado": "EC",
                     "estado": "INTERNACIONAL",
                     "confianza": 1.0,
                     "fuente": "test",
                     "evidencias": [".com foreign market"],
                 }):
                resultado = procesos.encolar_scrapers_validados_pendientes()
            self.assertEqual(resultado["revalidaciones_por_motor"], 0)
            self.assertEqual(resultado["fuera_mercado"], 1)
            self.assertIn(dominio, progreso["scrapers_cuarentena"])
            self.assertIn(dominio, progreso["cola_internacional"])
            self.assertFalse(progreso["cola_ejecucion"])
            guardar.assert_called_once()

    def test_explicitly_skipped_store_is_not_released_from_quarantine(self):
        with tempfile.TemporaryDirectory() as tmp:
            dominio = "store.example.com.ar"
            scraper = os.path.join(tmp, f"scraper_{procesos.slug_dominio(dominio)}.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write("# validated scraper")
            progreso = {
                "scrapers_validados": [dominio],
                "cola_ejecucion": [],
                "saltados": [dominio],
                "descartados_triaje": [],
                "scrapers_cuarentena": {
                    dominio: {"engine_fingerprint": "sha256:engine-v1"}
                },
            }
            with patch("core.procesos.OUT_DIR", tmp), \
                 patch("core.procesos.cargar_progreso", return_value=progreso), \
                 patch("core.procesos.guardar_progreso") as guardar, \
                 patch("core.procesos.obtener_scrapers_activos", return_value={}), \
                 patch("core.procesos.calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v2"), \
                 patch("core.procesos.cargar_mapa_mercados", return_value={}), \
                 patch("core.procesos.clasificar_dominio", return_value={"mercado": "AR", "estado": "AR_ACTIVO"}):
                resultado = procesos.encolar_scrapers_validados_pendientes()
            self.assertEqual(resultado["omitidos"], 1)
            self.assertIn(dominio, progreso["scrapers_cuarentena"])
            self.assertFalse(progreso.get("scrapers_cuarentena_historial"))
            guardar.assert_not_called()

    def test_auditor_resets_previous_rescue_counters_only_once_per_engine_fingerprint(self):
        estado = {
            "rescates": 2,
            "fallos_reparacion": 2,
            "sin_avance": 5,
            "ultimo_attempt_rescatado": "old-attempt",
        }
        reparacion = {"revalidacion_motor_fingerprint": "sha256:engine-v2", "revalidacion_motor_en": "2026-12-26T01:00:00Z"}
        self.assertTrue(_reiniciar_contadores_si_cambio_motor(estado, reparacion))
        self.assertEqual(estado["rescates"], 0)
        self.assertEqual(estado["fallos_reparacion"], 0)
        self.assertEqual(estado["sin_avance"], 0)
        self.assertEqual(estado["motor_fingerprint"], "sha256:engine-v2")
        estado["rescates"] = 1
        self.assertFalse(_reiniciar_contadores_si_cambio_motor(estado, reparacion))
        self.assertEqual(estado["rescates"], 1)

    def test_repair_failures_are_persisted_across_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "progreso.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"scrapers_cuarentena": {}, "scrapers_reparaciones": {}}, f)
            with patch.object(memoria_evolutiva, "PROGRESO_FILE", path):
                with patch.object(memoria_evolutiva, "sincronizar_aprendizaje_desde_cloud"):
                    with patch.object(memoria_evolutiva, "guardar_estado_cloud"):
                        primero = memoria_evolutiva.registrar_resultado_reparacion_scraper(
                            "store.example.com.ar", "SIN_PARCHE", "attempt-1", "Gemini no propuso código"
                        )
                        segundo = memoria_evolutiva.registrar_resultado_reparacion_scraper(
                            "store.example.com.ar", "SIN_PARCHE", "attempt-2", "El segundo parche tampoco fue válido"
                        )
            self.assertEqual(primero["fallos_consecutivos"], 1)
            self.assertFalse(primero["cuarentena_recomendada"])
            self.assertEqual(segundo["fallos_consecutivos"], 2)
            self.assertTrue(segundo["cuarentena_recomendada"])

    def test_runner_captures_guardadas_from_scraper_progress_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_dir = scraper_runner._DIR
            old_estado = dict(scraper_runner.ESTADO)
            scraper_runner._DIR = Path(tmp)
            scraper_runner.ESTADO.clear()
            salida = io.StringIO()
            try:
                capturador = scraper_runner._CapturadorProgreso(salida)
                capturador.write("[PROGRESO] Visitadas: 82 | Guardadas: 11 | Cola: 9\n")
                self.assertEqual(scraper_runner.ESTADO["progreso_scraper"]["visitadas"], 82)
                self.assertEqual(scraper_runner.ESTADO["progreso_scraper"]["guardadas"], 11)
                self.assertIn("Guardadas: 11", salida.getvalue())
            finally:
                scraper_runner._DIR = old_dir
                scraper_runner.ESTADO.clear()
                scraper_runner.ESTADO.update(old_estado)

    def test_queue_seed_does_not_requeue_quarantined_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            scraper = os.path.join(tmp, "scraper_store_example_com_ar.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write("# validated scraper")
            progreso = {
                "scrapers_validados": ["store.example.com.ar"],
                "cola_ejecucion": [],
                "saltados": [],
                "descartados_triaje": [],
                "scrapers_cuarentena": {
                    "store.example.com.ar": {"motivo": "no extrae productos"}
                },
            }
            with patch("core.procesos.OUT_DIR", tmp), \
                 patch("core.procesos.cargar_progreso", return_value=progreso), \
                 patch("core.procesos.guardar_progreso") as guardar, \
                 patch("core.procesos.obtener_scrapers_activos", return_value={}), \
                 patch("core.procesos.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}):
                resultado = procesos.encolar_scrapers_validados_pendientes()
            self.assertEqual(resultado["en_cuarentena"], 1)
            self.assertEqual(resultado["encolados"], 0)
            self.assertEqual(progreso["cola_ejecucion"], [])
            guardar.assert_not_called()


    def test_validated_legacy_skip_is_revalidated_once_and_requeued(self):
        with tempfile.TemporaryDirectory() as tmp:
            dominio = "store.example.com.ar"
            scraper = os.path.join(tmp, f"scraper_{procesos.slug_dominio(dominio)}.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write("# validated scraper")
            progreso = {
                "scrapers_validados": [dominio],
                "cola_ejecucion": [],
                "saltados": [dominio],
                "saltados_detalle": {},
                "descartados_triaje": [],
                "scrapers_cuarentena": {},
                "scrapers_reparaciones": {dominio: {"fallos_consecutivos": 2}},
            }
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-queue-skip", "GITHUB_RUN_ATTEMPT": "1"}):
                with patch("core.procesos.OUT_DIR", tmp), \\
                     patch("core.procesos.cargar_progreso", return_value=progreso), \\
                     patch("core.procesos.guardar_progreso") as guardar, \\
                     patch("core.procesos.obtener_scrapers_activos", return_value={}), \\
                     patch("core.procesos.calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v2"), \\
                     patch("core.procesos.cargar_mapa_mercados", return_value={}), \\
                     patch("core.procesos.clasificar_dominio", return_value={"mercado": "AR", "estado": "AR_ACTIVO"}):
                    resultado = procesos.encolar_scrapers_validados_pendientes()
            self.assertEqual(resultado["revalidaciones_saltados"], 1)
            self.assertEqual(resultado["encolados"], 1)
            self.assertEqual(progreso["cola_ejecucion"], [dominio])
            self.assertNotIn(dominio, progreso["saltados"])
            self.assertEqual(len(progreso["saltados_historial"]), 1)
            self.assertEqual(progreso["saltados_revalidacion_workflow_count"], 1)
            self.assertEqual(progreso["scrapers_reparaciones"][dominio]["fallos_consecutivos"], 0)
            guardar.assert_called_once()

    def test_validated_skip_with_same_engine_fingerprint_stays_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            dominio = "store.example.com.ar"
            scraper = os.path.join(tmp, f"scraper_{procesos.slug_dominio(dominio)}.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write("# validated scraper")
            progreso = {
                "scrapers_validados": [dominio],
                "cola_ejecucion": [],
                "saltados": [dominio],
                "saltados_detalle": {
                    dominio: {"engine_fingerprint": "sha256:engine-v2"}
                },
                "descartados_triaje": [],
                "scrapers_cuarentena": {},
            }
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-queue-skip-same", "GITHUB_RUN_ATTEMPT": "1"}):
                with patch("core.procesos.OUT_DIR", tmp), \\
                     patch("core.procesos.cargar_progreso", return_value=progreso), \\
                     patch("core.procesos.guardar_progreso") as guardar, \\
                     patch("core.procesos.obtener_scrapers_activos", return_value={}), \\
                     patch("core.procesos.calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v2"), \\
                     patch("core.procesos.cargar_mapa_mercados", return_value={}), \\
                     patch("core.procesos.clasificar_dominio", return_value={"mercado": "AR", "estado": "AR_ACTIVO"}):
                    resultado = procesos.encolar_scrapers_validados_pendientes()
            self.assertEqual(resultado["revalidaciones_saltados"], 0)
            self.assertEqual(resultado["encolados"], 0)
            self.assertIn(dominio, progreso["saltados"])
            self.assertFalse(progreso["cola_ejecucion"])
            guardar.assert_not_called()

    def test_quarantine_revalidation_clears_duplicate_automatic_skip_marker(self):
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp:
            dominio = "store.example.com.ar"
            scraper = os.path.join(tmp, f"scraper_{procesos.slug_dominio(dominio)}.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write("# validated scraper")
            old_timestamp = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
            progreso = {
                "scrapers_validados": [dominio],
                "cola_ejecucion": [],
                "saltados": [dominio],
                "saltados_detalle": {},
                "descartados_triaje": [],
                "scrapers_cuarentena": {
                    dominio: {
                        "motivo": "dos reparaciones fallidas",
                        "actualizado_en": old_timestamp,
                    }
                },
            }
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-quarantine-duplicate", "GITHUB_RUN_ATTEMPT": "1"}):
                with patch("core.procesos.OUT_DIR", tmp), \\
                     patch("core.procesos.cargar_progreso", return_value=progreso), \\
                     patch("core.procesos.guardar_progreso") as guardar, \\
                     patch("core.procesos.obtener_scrapers_activos", return_value={}), \\
                     patch("core.procesos.calcular_fingerprint_motor_scrapers", return_value="sha256:engine-v2"), \\
                     patch("core.procesos.cargar_mapa_mercados", return_value={}), \\
                     patch("core.procesos.clasificar_dominio", return_value={"mercado": "AR", "estado": "AR_ACTIVO"}):
                    resultado = procesos.encolar_scrapers_validados_pendientes()
            self.assertEqual(resultado["revalidaciones_por_motor"], 1)
            self.assertEqual(resultado["revalidaciones_saltados"], 1)
            self.assertNotIn(dominio, progreso["scrapers_cuarentena"])
            self.assertNotIn(dominio, progreso["saltados"])
            self.assertEqual(len(progreso["scrapers_cuarentena_historial"]), 1)
            self.assertEqual(len(progreso["saltados_historial"]), 1)
            guardar.assert_called_once()


if __name__ == "__main__":
    unittest.main()
