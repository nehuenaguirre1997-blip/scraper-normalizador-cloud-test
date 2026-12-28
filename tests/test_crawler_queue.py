import unittest

from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas
from generador.validador import verificar_codigo_soporte_paginacion


VALID_SCRAPER_QUEUE_CONSUMER = """
from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas

visitadas_set = cargar_urls_visitadas(cursor.fetchall())
cola = ColaURLsDeduplicada(visitadas=visitadas_set, max_pendientes=10000)
cola.appendleft("https://tienda.example/producto/muestra")
cola.append("https://tienda.example/page/2")

def extraer_producto(url, html):
    return None

def recorrer():
    page = 2
    while cola:
        url_actual = cola.popleft()
"""


class ColaURLsDeduplicadaTests(unittest.TestCase):
    def test_ast_validator_accepts_the_shared_queue_fifo_consumer(self):
        ok, message = verificar_codigo_soporte_paginacion(VALID_SCRAPER_QUEUE_CONSUMER)
        self.assertTrue(ok, message)

    def test_ast_validator_accepts_chained_sqlite_execute_fetchall(self):
        # Forma usada por scrapers generados: execute(...).fetchall() es
        # equivalente a cursor.execute(...); cursor.fetchall().
        source = VALID_SCRAPER_QUEUE_CONSUMER.replace(
            "cargar_urls_visitadas(cursor.fetchall())",
            'cargar_urls_visitadas(cursor.execute("SELECT url FROM urls_visitadas").fetchall())',
        )
        ok, message = verificar_codigo_soporte_paginacion(source)
        self.assertTrue(ok, message)

    def test_ast_validator_rejects_numeric_comparison_of_pending_url_set(self):
        source = VALID_SCRAPER_QUEUE_CONSUMER.replace(
            "while cola:",
            "while cola.pendientes > 0:",
        )
        ok, message = verificar_codigo_soporte_paginacion(source)
        self.assertFalse(ok)
        self.assertIn("QUEUE_PENDING_COUNT_MISMATCH", message)

    def test_ast_validator_rejects_pop_on_the_shared_queue(self):
        source = VALID_SCRAPER_QUEUE_CONSUMER.replace("cola.popleft()", "cola.pop()")
        ok, message = verificar_codigo_soporte_paginacion(source)
        self.assertFalse(ok)
        self.assertIn("QUEUE_POP_UNSUPPORTED", message)

    def test_ast_validator_requires_popleft_on_the_shared_queue(self):
        source = VALID_SCRAPER_QUEUE_CONSUMER.replace(
            "        url_actual = cola.popleft()\n",
            "        pass\n",
        )
        ok, message = verificar_codigo_soporte_paginacion(source)
        self.assertFalse(ok)
        self.assertIn("QUEUE_CONSUMER_REQUIRED", message)

    def test_deduplicates_urls_already_pending_across_both_priorities(self):
        cola = ColaURLsDeduplicada(max_pendientes=10)
        self.assertTrue(cola.append("https://tienda.com.ar/categoria/a"))
        self.assertFalse(cola.appendleft("https://tienda.com.ar/categoria/a"))
        self.assertFalse(cola.append("https://tienda.com.ar/categoria/a"))
        self.assertEqual(len(cola), 1)
        self.assertEqual(cola.metricas()["duplicadas"], 2)

    def test_deduplicates_urls_already_visited(self):
        visitadas = {"https://tienda.com.ar/producto/1"}
        cola = ColaURLsDeduplicada(visitadas=visitadas)
        self.assertFalse(cola.append("https://tienda.com.ar/producto/1"))
        self.assertEqual(len(cola), 0)
        self.assertEqual(cola.metricas()["duplicadas"], 1)

    def test_priority_and_queue_set_are_released_when_popped(self):
        cola = ColaURLsDeduplicada(max_pendientes=10)
        cola.append("https://tienda.com.ar/categoria/a")
        cola.appendleft("https://tienda.com.ar/producto/muestra")
        self.assertIsInstance(cola.pendientes, frozenset)
        self.assertEqual(cola.pendientes, {
            "https://tienda.com.ar/producto/muestra",
            "https://tienda.com.ar/categoria/a",
        })
        self.assertEqual(cola.popleft(), "https://tienda.com.ar/producto/muestra")
        self.assertEqual(cola.popleft(), "https://tienda.com.ar/categoria/a")
        self.assertEqual(len(cola), 0)
        # Once the caller persists a visited URL in the shared set, it is rejected.
        cola.visitadas.add("https://tienda.com.ar/producto/muestra")
        self.assertFalse(cola.append("https://tienda.com.ar/producto/muestra"))

    def test_pending_limit_is_hard_and_counted(self):
        cola = ColaURLsDeduplicada(max_pendientes=2)
        self.assertTrue(cola.append("https://tienda.com.ar/1"))
        self.assertTrue(cola.append("https://tienda.com.ar/2"))
        self.assertFalse(cola.append("https://tienda.com.ar/3"))
        self.assertEqual(len(cola), 2)
        self.assertEqual(cola.metricas()["descartadas_por_limite"], 1)


    def test_loads_sqlite_tuple_rows_as_string_urls(self):
        filas = [
            ("https://tienda.com.ar/producto/1",),
            ("https://tienda.com.ar/categoria/a", 123),
            ("",),
            ("https://tienda.com.ar/producto/1",),
        ]
        visitadas = cargar_urls_visitadas(filas)
        self.assertEqual(
            visitadas,
            {
                "https://tienda.com.ar/producto/1",
                "https://tienda.com.ar/categoria/a",
            },
        )
        self.assertTrue(all(isinstance(url, str) for url in visitadas))

    def test_empty_urls_are_ignored_and_constructor_clamps_limit(self):
        cola = ColaURLsDeduplicada(max_pendientes=0)
        self.assertEqual(cola.max_pendientes, 1)
        self.assertFalse(cola.append(""))
        self.assertEqual(len(cola), 0)

    def test_constructor_never_allows_more_than_ten_thousand_pending(self):
        cola = ColaURLsDeduplicada(max_pendientes=100_000)
        self.assertEqual(cola.max_pendientes, 10_000)


    def test_validation_mode_stops_after_seed_urls_without_crawling_navigation(self):
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {"SCRAPER_VALIDATION_MAX_VISITS": "2"}):
            cola = ColaURLsDeduplicada(max_pendientes=100)
            cola.append("https://tienda.example/sitemap.xml")
            cola.appendleft("https://tienda.example/producto/1")
            cola.appendleft("https://tienda.example/producto/2")

            self.assertEqual(cola.popleft(), "https://tienda.example/producto/2")
            self.assertEqual(cola.popleft(), "https://tienda.example/producto/1")
            self.assertEqual(len(cola), 0)
            self.assertFalse(cola)
            self.assertFalse(cola.append("https://tienda.example/categoria/a"))
            self.assertEqual(cola.metricas()["urls_extraidas"], 2)
            self.assertEqual(cola.metricas()["max_visitas_validacion"], 2)

    def test_validation_visit_cap_is_disabled_by_default_and_clamped(self):
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {"SCRAPER_VALIDATION_MAX_VISITS": "100000"}):
            cola = ColaURLsDeduplicada(max_pendientes=100)
        self.assertEqual(cola.max_visitas_validacion, 10_000)

        with patch.dict(os.environ, {}, clear=True):
            normal = ColaURLsDeduplicada(max_pendientes=100)
        self.assertEqual(normal.max_visitas_validacion, 0)


if __name__ == "__main__":
    unittest.main()
