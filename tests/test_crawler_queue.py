import unittest

from core.crawler_queue import ColaURLsDeduplicada, cargar_urls_visitadas


class ColaURLsDeduplicadaTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
