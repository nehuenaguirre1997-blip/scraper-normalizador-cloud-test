import copy
import json
import os
import tempfile
import unittest
import sqlite3
from unittest.mock import patch

from core.memoria_evolutiva import (
    _fusionar_memorias,
    calcular_fingerprint_motor_scrapers,
    clasificar_error_scraping,
    motivo_revalidacion_cuarentena,
    registrar_error_recurrente,
    registrar_revalidacion_scraper_cuarentena,
)
from core import memoria_evolutiva
from generador import radiografia
from generador.sintetizador import REGLAS_SCRAPER_PROMPT
from generador.triaje import normalizar_tiendas_entrada
from generador.validador import auditar_db_prueba, validar_ean_gs1, verificar_soporte_paginacion


class EvolutionLearningTests(unittest.TestCase):
    def test_engine_fingerprint_is_stable_and_changes_when_shared_file_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "core"))
            path = os.path.join(tmp, "core", "engine.py")
            with open(path, "w", encoding="utf-8") as f:
                f.write("VERSION = 1")
            first = calcular_fingerprint_motor_scrapers(tmp, ["core/engine.py"])
            second = calcular_fingerprint_motor_scrapers(tmp, ["core/engine.py"])
            self.assertEqual(first, second)
            with open(path, "w", encoding="utf-8") as f:
                f.write("VERSION = 2")
            changed = calcular_fingerprint_motor_scrapers(tmp, ["core/engine.py"])
            self.assertNotEqual(first, changed)

    def test_engine_fingerprint_tracks_runtime_url_policy(self):
        self.assertIn(
            "core/scraper_url_policy.py",
            memoria_evolutiva.ARCHIVOS_FINGERPRINT_MOTOR,
        )

    def test_legacy_quarantine_requires_minimum_age_before_revalidation(self):
        from datetime import datetime, timedelta, timezone

        now = datetime(2026, 12, 26, 1, 0, tzinfo=timezone.utc)
        reciente = {"actualizado_en": (now - timedelta(hours=2)).isoformat()}
        antigua = {"actualizado_en": (now - timedelta(hours=48)).isoformat()}
        sin_fecha = {"motivo": "legacy"}
        self.assertIsNone(motivo_revalidacion_cuarentena(reciente, "sha256:engine-v2", ahora=now))
        self.assertEqual(
            motivo_revalidacion_cuarentena(antigua, "sha256:engine-v2", ahora=now),
            "CUARENTENA_LEGACY_REVALIDADA_POR_ANTIGUEDAD",
        )
        self.assertIsNone(motivo_revalidacion_cuarentena(sin_fecha, "sha256:engine-v2", ahora=now))

    def test_versioned_quarantine_revalidates_only_after_shared_engine_changes(self):
        registro = {"engine_fingerprint": "sha256:engine-v1"}
        self.assertIsNone(motivo_revalidacion_cuarentena(registro, "sha256:engine-v1"))
        self.assertEqual(
            motivo_revalidacion_cuarentena(registro, "sha256:engine-v2"),
            "MOTOR_COMPARTIDO_ACTUALIZADO",
        )

    def test_quarantine_revalidation_clears_legacy_skip_marks_and_preserves_terminal_states(self):
        domain = "dipa.ar"
        progress = {
            "scrapers_cuarentena": {
                domain: {
                    "motivo": "SIN_MEJORA",
                    "engine_fingerprint": "sha256:engine-v1",
                }
            },
            "scrapers_cuarentena_historial": [],
            "scrapers_reparaciones": {
                domain: {
                    "fallos_consecutivos": 2,
                    "cuarentena_recomendada": True,
                    "pendiente_verificacion": True,
                }
            },
            "scrapers_validados": ["www.dipa.ar", "supercoco.com.ar"],
            "saltados": ["DIPA.AR", "farmamix.com.ar"],
            "completados": ["dipa.ar"],
            "descartados_triaje": ["dipa.ar", "otro.example"],
        }

        historico = registrar_revalidacion_scraper_cuarentena(
            progress,
            domain,
            "sha256:engine-v2",
            "MOTOR_COMPARTIDO_ACTUALIZADO",
        )

        self.assertIsNotNone(historico)
        self.assertNotIn(domain, progress["scrapers_cuarentena"])
        self.assertEqual(progress["scrapers_cuarentena_historial"][-1]["motivo_revalidacion"],
                         "MOTOR_COMPARTIDO_ACTUALIZADO")
        self.assertEqual(progress["scrapers_validados"], ["supercoco.com.ar"])
        self.assertEqual(progress["saltados"], ["farmamix.com.ar"])
        self.assertEqual(progress["completados"], ["dipa.ar"])
        self.assertEqual(progress["descartados_triaje"], ["dipa.ar", "otro.example"])
        repair = progress["scrapers_reparaciones"][domain]
        self.assertEqual(repair["fallos_consecutivos"], 0)
        self.assertFalse(repair["cuarentena_recomendada"])
        self.assertFalse(repair["pendiente_verificacion"])

    def test_merge_keeps_existing_platform_patterns(self):
        local = {
            "version": 2,
            "total_exitos": 4,
            "plataformas": {
                "Shopify": {
                    "exitos": 2,
                    "patrones": [
                        {"dominio_origen": "a.example", "fecha": "2026-01-01", "estrategia": "A", "score": 90}
                    ],
                }
            },
            "anti_patrones": {},
            "patrones_globales": [],
            "reglas_evolutivas_globales": [],
        }
        remote = {
            "plataformas": {
                "Shopify": {
                    "exitos": 5,
                    "patrones": [
                        {"dominio_origen": "b.example", "fecha": "2026-01-02", "estrategia": "B", "score": 95}
                    ],
                }
            }
        }
        merged = _fusionar_memorias(local, remote)
        self.assertEqual(merged["plataformas"]["Shopify"]["exitos"], 5)
        domains = {p["dominio_origen"] for p in merged["plataformas"]["Shopify"]["patrones"]}
        self.assertEqual(domains, {"a.example", "b.example"})
        self.assertEqual(merged["version"], 3)

    def test_repeated_failure_taxonomy(self):
        self.assertEqual(
            clasificar_error_scraping("No separa cola entre fichas (appendleft) y paginación (append)"),
            "PRIORITY_QUEUE",
        )
        self.assertEqual(clasificar_error_scraping("Categoría basura en url_muestra_1"), "BAD_CATEGORY")
        self.assertEqual(clasificar_error_scraping("Falta soporte de paginación"), "PAGINATION")
        self.assertEqual(
            clasificar_error_scraping("Solo 1/10 válidos. SQLite: 1 filas (1 válidas)."),
            "INSUFFICIENT_PRODUCTS",
        )
        self.assertEqual(clasificar_error_scraping("SQLite: 1 filas (1 válidas)"), "OTHER")
        self.assertEqual(
            clasificar_error_scraping("sqlite3.OperationalError: database is locked"),
            "SQLITE_LOCK",
        )


    def test_prompt_requires_deduplicated_bounded_queue(self):
        self.assertIn("ColaURLsDeduplicada", REGLAS_SCRAPER_PROMPT)
        self.assertIn("max_pendientes=10000", REGLAS_SCRAPER_PROMPT)
        self.assertIn("cargar_urls_visitadas(cursor.fetchall())", REGLAS_SCRAPER_PROMPT)
        self.assertIn("QUEUE_DEDUP_REQUIRED", REGLAS_SCRAPER_PROMPT)

    def test_vtex_is_archived_but_not_returned_to_scraping(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = os.path.join(tmp, "urls_vtex_analisis.json")
            data = {
                "tiendas_agrupadas": [
                    {
                        "dominio": "tienda-vtex.example",
                        "plataforma": "VTEX",
                        "urls_muestra": [{"url": "https://tienda-vtex.example/producto/a", "ean": "4006381333931"}],
                    },
                    {
                        "dominio": "tienda-shopify.example",
                        "plataforma": "Shopify",
                        "urls_muestra": [{"url": "https://tienda-shopify.example/p/a", "ean": "4006381333931"}],
                    },
                ],
                "urls": [
                    {"url": "https://otra-vtex.example/p/b", "ean": "4006381333931", "plataforma": "VTEX"}
                ],
            }
            with patch("generador.triaje.VTEX_ARCHIVE_FILE", archive), patch("generador.triaje.guardar_estado_cloud") as guardar_cloud:
                activas = normalizar_tiendas_entrada(data)
            self.assertEqual([t["dominio"] for t in activas], ["tienda-shopify.example"])
            with open(archive, "r", encoding="utf-8") as f:
                guardado = json.load(f)
            guardar_cloud.assert_called_once_with("urls_vtex_analisis", guardado)
            self.assertFalse(guardado["usable_en_scraping"])
            self.assertEqual(guardado["total_tiendas"], 1)
            self.assertEqual(guardado["total_registros"], 1)
            self.assertIn(
                "https://tienda-vtex.example/producto/a",
                guardado["tiendas_agrupadas"][0]["urls_muestra"][0]["url"],
            )

    def test_validator_uses_ast_and_requires_executable_queue_calls(self):
        good = """
import sqlite3
from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas
from core.sqlite_product_store import AlmacenProductosSQLite
from core.validacion_producto import validar_ean_gs1
def validar_ean(ean):
    return validar_ean_gs1(str(ean or '').strip())
def extraer_producto(url, html):
    return None
def recorrer(cursor, db_path, item):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS productos (ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT)")
    visitadas_set = cargar_urls_visitadas(cursor.fetchall())
    cola = ColaURLsDeduplicada(visitadas=visitadas_set, max_pendientes=10000)
    cola.appendleft('/producto/1')
    cola.append('/categoria?page=2')
    while cola:
        url_actual = cola.popleft()
        almacen_productos = AlmacenProductosSQLite(conn)
        almacen_productos.guardar(item)
        conn.commit()
"""
        bad = """
def extraer_producto(url, html):
    return None
# deque.appendleft and append are mentioned only in this comment.
def recorrer():
    cola = []
    cola.append('/categoria?page=2')
"""
        split_queues = """
from collections import deque
def extraer_producto(url, html):
    return None
def recorrer():
    fichas = deque()
    enlaces = deque()
    fichas.appendleft('/producto/1')
    enlaces.append('/categoria?page=2')
"""
        attribute_only = """
from collections import deque
def extraer_producto(url, html):
    return None
def recorrer():
    cola = deque()
    alta_prioridad = cola.appendleft
    paginacion = cola.append
"""
        with tempfile.TemporaryDirectory() as tmp:
            good_path = os.path.join(tmp, "good.py")
            bad_path = os.path.join(tmp, "bad.py")
            split_path = os.path.join(tmp, "split.py")
            attribute_path = os.path.join(tmp, "attribute_only.py")
            with open(good_path, "w", encoding="utf-8") as f:
                f.write(good)
            with open(bad_path, "w", encoding="utf-8") as f:
                f.write(bad)
            with open(split_path, "w", encoding="utf-8") as f:
                f.write(split_queues)
            with open(attribute_path, "w", encoding="utf-8") as f:
                f.write(attribute_only)
            ok, message = verificar_soporte_paginacion(good_path)
            self.assertTrue(ok, message)
            for path in (bad_path, split_path, attribute_path):
                ok, message = verificar_soporte_paginacion(path)
                self.assertFalse(ok)
                self.assertIn("NO_PRIORITY_QUEUE", message)

    def test_validator_rejects_unbounded_deque_even_with_priority_calls(self):
        legacy_deque = """
from collections import deque
def extraer_producto(url, html):
    return None
def recorrer():
    cola = deque()
    cola.appendleft('/producto/1')
    cola.append('/categoria?page=2')
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "legacy_deque.py")
            with open(path, "w", encoding="utf-8") as f:
                f.write(legacy_deque)
            ok, message = verificar_soporte_paginacion(path)
        self.assertFalse(ok)
        self.assertIn("QUEUE_DEDUP_REQUIRED", message)

    def test_validator_rejects_deduplicated_queue_without_visited_set_or_cap(self):
        no_visited_set = """
from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas
def extraer_producto(url, html):
    return None
def recorrer():
    visitadas_set = set()
    cola = ColaURLsDeduplicada(visitadas=visitadas_set, max_pendientes=10000)
    cola.appendleft('/producto/1')
    cola.append('/categoria?page=2')
"""
        no_cap = """
from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas
def extraer_producto(url, html):
    return None
def recorrer(cursor):
    visitadas_set = cargar_urls_visitadas(cursor.fetchall())
    cola = ColaURLsDeduplicada(visitadas=visitadas_set, max_pendientes=10001)
    cola.appendleft('/producto/1')
    cola.append('/categoria?page=2')
"""
        with tempfile.TemporaryDirectory() as tmp:
            for nombre, codigo in (("no_visited.py", no_visited_set), ("no_cap.py", no_cap)):
                path = os.path.join(tmp, nombre)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(codigo)
                ok, message = verificar_soporte_paginacion(path)
                self.assertFalse(ok)
                self.assertIn("QUEUE_DEDUP_REQUIRED", message)

    def test_validator_requires_loaded_visited_set_to_be_passed_to_queue(self):
        wrong_set = """
from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas
def extraer_producto(url, html):
    return None
def recorrer(cursor):
    visitadas_set = cargar_urls_visitadas(cursor.fetchall())
    otra_set = set()
    cola = ColaURLsDeduplicada(visitadas=otra_set, max_pendientes=10000)
    cola.appendleft('/producto/1')
    cola.append('/categoria?page=2')
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "wrong_set.py")
            with open(path, "w", encoding="utf-8") as f:
                f.write(wrong_set)
            ok, message = verificar_soporte_paginacion(path)
        self.assertFalse(ok)
        self.assertIn("QUEUE_DEDUP_REQUIRED", message)

    def test_gs1_validation(self):
        self.assertEqual(validar_ean_gs1("4006381333931"), "4006381333931")
        self.assertIsNone(validar_ean_gs1("4006381333932"))

    def test_validator_never_falls_back_to_another_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            other_db = os.path.join(tmp, "other.db")
            missing_db = os.path.join(tmp, "expected.db")
            conn = sqlite3.connect(other_db)
            conn.execute(
                "CREATE TABLE productos (ean TEXT, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT)"
            )
            conn.commit()
            conn.close()
            count, rows, diag = auditar_db_prueba(missing_db, 0)
            self.assertEqual(count, 0)
            self.assertEqual(rows, [])
            self.assertIn("No se creó el SQLite de prueba", diag)


    def test_prevention_is_persisted_in_error_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "memoria_patrones.json")
            with patch.object(memoria_evolutiva, "MEMORIA_PATRONES_FILE", path):
                with patch.object(memoria_evolutiva, "cargar_estado_cloud", return_value=None):
                    with patch.object(memoria_evolutiva, "guardar_estado_cloud"):
                        key = registrar_error_recurrente(
                            "Shopify", "tienda.example",
                            "No separa cola entre fichas (appendleft) y paginación (append)",
                            prevencion="Revisar estructura de deque en crawler.",
                        )
            self.assertEqual(key, "PRIORITY_QUEUE")
            with open(path, "r", encoding="utf-8") as f:
                memory = json.load(f)
            item = memory["errores_recurrentes"][0]
            self.assertIn("appendleft()", item["prevencion"])
            self.assertIn("append()", item["prevencion"])
            self.assertEqual(item["dominios"], ["tienda.example"])

    def test_sensor_weights_adapt_after_brand_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sensores.json")
            with patch.object(radiografia, "SENSORES_RADIOGRAFIA_FILE", path):
                with patch.object(radiografia, "_leer_o_hidratar_json", return_value=copy.deepcopy(radiografia.DEFAULT_SENSORES)):
                    with patch.object(radiografia, "guardar_estado_cloud"):
                        before = copy.deepcopy(radiografia.DEFAULT_SENSORES)
                        radiografia.registrar_fallo_sensor("Shopify", "MISSING_BRAND", "marca vacía")
            with open(path, "r", encoding="utf-8") as f:
                updated = json.load(f)
            self.assertGreater(updated["keywords_nodos"]["brand"], before["keywords_nodos"]["brand"])
            self.assertGreater(
                updated["presupuesto_caracteres"]["max_nodos_clave"],
                before["presupuesto_caracteres"]["max_nodos_clave"],
            )

    def test_sitemap_prompt_uses_one_runtime_escape(self):
        self.assertIn("r'<loc>\\s*", REGLAS_SCRAPER_PROMPT)

    def test_scraper_prompt_filters_assets_and_uses_polite_request_rate(self):
        self.assertIn("urljoin(url_actual, href)", REGLAS_SCRAPER_PROMPT)
        self.assertIn("facebook.com", REGLAS_SCRAPER_PROMPT)
        self.assertIn("whatsappbusiness.com", REGLAS_SCRAPER_PROMPT)
        self.assertIn("threads.com", REGLAS_SCRAPER_PROMPT)
        self.assertIn("límites DNS exactos", REGLAS_SCRAPER_PROMPT)
        self.assertIn("No descubrir URLs desde", REGLAS_SCRAPER_PROMPT)
        self.assertIn("nunca bajar de `0.75`", REGLAS_SCRAPER_PROMPT)
        self.assertNotIn("max(0.06", REGLAS_SCRAPER_PROMPT)


if __name__ == "__main__":
    unittest.main()
